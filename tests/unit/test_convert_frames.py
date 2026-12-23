"""A result as polars and pandas frames: one type per column, read column by
column, named exactly as the records are.

polars is the reference: the expected values are literals for it, and the
pandas frame is compared with it. Every test that needs polars or pandas
asks for it through ``pytest.importorskip``, so the module runs, and the
missing-package tests pass, where neither is installed.
"""

from __future__ import annotations

import gc
import importlib
import math
import sys
import weakref
from datetime import datetime, timezone

import pytest

from cendat.contracts import (
    ALL,
    Clause,
    Column,
    ConversionError,
    Coverage,
    IncompleteResultError,
    Intent,
    LevelRef,
    Partition,
    PartitionCoverage,
    ProductRef,
    Query,
    QueryError,
    RunStateError,
    Target,
    Variables,
)
from cendat.contracts.sentinels import SENTINELS
from cendat.convert import to_pandas, to_polars
from cendat.engine.store import Segment, StoredResult, StoredSet

ACS23 = ProductRef(dataset="acs/acs5", vintage=2023)
ACS22 = ProductRef(dataset="acs/acs5", vintage=2022)
DEC = ProductRef(dataset="dec/pl", vintage=2020)
PUMS = ProductRef(dataset="acs/acs1/pums", vintage=2023)
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
STATE = LevelRef(name="state", sumlev="040", requires=())


@pytest.fixture
def pl():
    return pytest.importorskip("polars")


@pytest.fixture
def pd():
    return pytest.importorskip("pandas")


# --------------------------------------------------------------------------
# Building results
# --------------------------------------------------------------------------


def measure(index, name, kind, occurrence=1):
    return Column(index=index, name=name, occurrence=occurrence, declared_type=kind, effective_type=kind)


def geo(index, name):
    return Column(index=index, name=name, role="geography")


def make_set(columns, rows, product=ACS23, level=COUNTY, parts=1):
    """A set of ``rows`` (tuples of text or None) in ``parts`` segments."""
    rows = list(rows)
    width = len(columns)
    segments = []
    step = max(1, -(-len(rows) // parts))
    for n, a in enumerate(range(0, len(rows), step)):
        segments.append(Segment.from_rows(rows[a:a + step], range(width), partition=f"p{n + 1:06d}", work=f"w{n + 1:06d}"))
    target = Target(product=product, level=level, measures=Variables(names=("B01001_001E",)))
    return StoredSet(target=target, columns=tuple(columns), segments=segments)


def _work(partitions):
    from cendat.contracts import Attempt, Expectation, Request, Work, WorkRecord

    out = []
    for pc in partitions:
        if pc.data not in ("answered", "empty"):
            continue
        p = pc.partition
        wid = f"w{len(out) + 1:06d}"
        request = Request(endpoint="data", product=ACS23, get=("A",), for_=("county", p.codes),
                          in_=tuple((n, ALL if c is ALL else (c,)) for n, c in p.path))
        work = Work(id=wid, kind="data", partitions=(p.id,), request=request, expects=Expectation(path=p.path, codes=p.codes))
        outcome = "ok" if pc.data == "answered" else "empty"
        out.append(WorkRecord(work=work, state=pc.data, attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome=outcome),)))
    return tuple(out)


def result_of(sets, unresolved=()):
    """A stored result holding ``sets``; the sets named in ``unresolved``
    lack their data."""
    intents = tuple(Intent(id=f"i{i + 1:04d}", target=i, clauses=(0,)) for i in range(len(sets)))
    parts = []
    for i, s in enumerate(sets):
        p = Partition(id=f"p{i + 1:06d}", target=i, clauses=(0,), path=(), codes=ALL)
        if i in unresolved:
            parts.append(PartitionCoverage(partition=p, data="unresolved", reason="server_error", rows=0))
        elif s.n_rows:
            parts.append(PartitionCoverage(partition=p, data="answered", rows=s.n_rows))
        else:
            parts.append(PartitionCoverage(partition=p, data="empty", rows=0))
    parts = tuple(parts)
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    q = Query(targets=tuple(s.target for s in sets), scope=(Clause(where={"state": "10"}),))
    return StoredResult(run_id="r-00000000000000aa", parent_run_id=None, query=q, plan_digest="sha256:00",
                        catalog_generation=1, started_at=now, finished_at=now, sets=tuple(sets),
                        coverage=Coverage(intents=intents, partitions=parts, work=_work(parts)))


def first_set():
    """ACS 2023: an integer column with a null, a float column, a repeated
    name, a data column called like a context column, and zero-padded codes."""
    columns = (
        measure(0, "POP", "int"),
        measure(1, "RATE", "float"),
        Column(index=2, name="NAME", role="name"),
        Column(index=3, name="NAME", occurrence=2, role="name"),
        Column(index=4, name="vintage"),
        geo(5, "state"),
        geo(6, "county"),
    )
    rows = [
        ("100", "0.5", "Kent", "Kent", "x1", "01", "001"),
        (None, "1.25", "Sussex", "Sussex", None, "01", "010"),
        ("-7", None, "New Castle", "NC", "x3", "10", "003"),
    ]
    return make_set(columns, rows, ACS23, parts=2)


def second_set():
    """ACS 2022: integer POP again, a float only it has, codes."""
    columns = (measure(0, "POP", "int"), measure(1, "EXTRA", "float"), geo(2, "state"), geo(3, "county"))
    rows = [("5", "2", "44", "007"), ("6", None, "44", "009")]
    return make_set(columns, rows, ACS22)


def empty_set():
    columns = (measure(0, "POP", "int"), geo(1, "state"), geo(2, "county"))
    return make_set(columns, [], ACS23)


def mixed():
    return result_of([first_set(), second_set(), empty_set()])


def mixes():
    """Two sets whose columns differ in type: MIX is an integer in one and a
    float in the other, TXT an integer in one and text in the other."""
    a = make_set((measure(0, "MIX", "int"), measure(1, "TXT", "int"), geo(2, "state")),
                 [("1", "7", "01"), (None, "8", "02")], ACS23, STATE)
    b = make_set((measure(0, "MIX", "float"), measure(1, "TXT", "string"), geo(2, "state")),
                 [("2.5", "N/A", "03")], ACS22, STATE)
    return result_of([a, b])


CONTEXT_KEYS = ["product", "vintage_ctx", "sumlev", "desc"]

#: The stacked typed frame of ``mixed()``, column by column.
EXPECTED_STACKED = {
    "product": ["acs/acs5"] * 5,
    "vintage_ctx": [2023, 2023, 2023, 2022, 2022],
    "sumlev": ["050"] * 5,
    "desc": ["county"] * 5,
    "POP": [100, None, -7, 5, 6],
    "RATE": [0.5, 1.25, None, None, None],
    "NAME": ["Kent", "Sussex", "New Castle", None, None],
    "NAME__2": ["Kent", "Sussex", "NC", None, None],
    "vintage": ["x1", None, "x3", None, None],
    "state": ["01", "01", "10", "44", "44"],
    "county": ["001", "010", "003", "007", "009"],
    "EXTRA": [None, None, None, 2.0, None],
}


def pandas_columns(frame, pd):
    """A pandas frame as ``{key: [values]}`` with ``None`` for a missing
    value and Python numbers."""
    out = {}
    for key in frame.columns:
        values = []
        for v in frame[key].tolist():
            if v is pd.NA or v is None or (isinstance(v, float) and math.isnan(v)):
                values.append(None)
            elif hasattr(v, "item"):
                values.append(v.item())
            else:
                values.append(v)
        out[key] = values
    return out


def polars_columns(frame):
    return {key: frame[key].to_list() for key in frame.columns}


def records_columns(result, **kw):
    records = list(result.to_records(**kw))
    keys = list(records[0]) if records else []
    return {k: [r[k] for r in records] for k in keys}


# --------------------------------------------------------------------------
# Parity
# --------------------------------------------------------------------------


def test_the_stacked_frame_has_the_expected_values_and_types(pl, pd):
    r = mixed()
    frame = to_polars(r, concat=True)
    assert frame.columns == list(EXPECTED_STACKED)
    assert polars_columns(frame) == EXPECTED_STACKED
    types = dict(zip(frame.columns, frame.dtypes))
    assert types["POP"] == pl.Int64 and types["RATE"] == pl.Float64 and types["EXTRA"] == pl.Float64
    assert types["vintage_ctx"] == pl.Int64 and types["state"] == pl.String and types["vintage"] == pl.String
    pframe = to_pandas(r, concat=True)
    assert list(pframe.columns) == list(EXPECTED_STACKED)
    assert pandas_columns(pframe, pd) == EXPECTED_STACKED
    assert str(pframe["POP"].dtype) == "Int64" and str(pframe["RATE"].dtype) == "Float64"
    assert isinstance(pframe["state"].dtype, pd.StringDtype) and isinstance(pframe["product"].dtype, pd.StringDtype)
    assert list(pframe.index) == list(range(5))


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize("make", ["mixed", "mixes"])
def test_polars_pandas_and_records_agree_cell_for_cell(pl, pd, typed, make):
    r = mixed() if make == "mixed" else mixes()
    for chosen in (None, [0], [1], [2], [1, 0], [2, 1, 0]) if make == "mixed" else (None, [0], [1], [1, 0]):
        want = records_columns(r, typed=typed, sets=chosen)
        got = polars_columns(to_polars(r, concat=True, typed=typed, sets=chosen))
        if want:
            assert got == want
        else:  # no rows: the frame still has the columns
            assert all(v == [] for v in got.values())
        assert pandas_columns(to_pandas(r, concat=True, typed=typed, sets=chosen), pd) == got
    for k, (pframe, frame) in enumerate(zip(to_pandas(r, typed=typed), to_polars(r, typed=typed))):
        assert pandas_columns(pframe, pd) == polars_columns(frame)
        want = records_columns(r, typed=typed, sets=[k])
        if want:
            assert polars_columns(frame) == want


def test_untyped_frames_are_text_as_received(pl, pd):
    r = mixed()
    frame = to_polars(r, concat=True, typed=False)
    assert set(frame.dtypes) == {pl.String}
    assert frame["POP"].to_list() == ["100", None, "-7", "5", "6"]
    assert frame["RATE"].to_list()[:2] == ["0.5", "1.25"] and frame["vintage_ctx"].to_list()[0] == "2023"
    pframe = to_pandas(r, concat=True, typed=False)
    assert all(isinstance(t, pd.StringDtype) for t in pframe.dtypes)


# --------------------------------------------------------------------------
# Rule 1: frames and stacking
# --------------------------------------------------------------------------


def test_one_frame_per_set_in_the_order_asked(pl, pd):
    r = mixed()
    frames = to_polars(r)
    assert isinstance(frames, list) and [f.height for f in frames] == [3, 2, 0]
    assert frames[1]["vintage"].to_list() == [2022, 2022]  # no data column is called vintage there
    assert frames[1].columns == ["product", "vintage", "sumlev", "desc", "POP", "EXTRA", "state", "county"]
    reordered = to_polars(r, sets=[1, 0])
    assert [f.height for f in reordered] == [2, 3]
    assert [len(f) for f in to_pandas(r, sets=[2, 1])] == [0, 2]
    assert to_polars(r, sets=[]) == [] and to_pandas(r, sets=[]) == []


def test_union_is_the_same_as_true(pl):
    r = mixed()
    assert to_polars(r, concat="union").equals(to_polars(r, concat=True))


def test_stacking_nothing_gives_an_empty_frame_with_its_columns(pl, pd):
    r = mixed()
    none = to_polars(r, concat=True, sets=[])
    assert none.height == 0 and none.columns == ["product", "vintage", "sumlev", "desc"]
    assert none.dtypes == [pl.String, pl.Int64, pl.String, pl.String]
    empty = to_polars(r, concat=True, sets=[2])
    assert empty.height == 0 and empty.columns == ["product", "vintage", "sumlev", "desc", "POP", "state", "county"]
    assert empty["POP"].dtype == pl.Int64
    pempty = to_pandas(r, concat=True, sets=[2])
    assert len(pempty) == 0 and list(pempty.columns) == empty.columns and str(pempty["POP"].dtype) == "Int64"
    assert list(to_pandas(r, concat=True, sets=[]).columns) == ["product", "vintage", "sumlev", "desc"]


def test_strict_stacks_sets_with_the_same_columns(pl, pd):
    a = make_set((measure(0, "POP", "int"), geo(1, "state")), [("1", "01")], ACS23, STATE)
    b = make_set((measure(0, "POP", "int"), geo(1, "state")), [("2", "02")], ACS22, STATE)
    r = result_of([a, b])
    frame = to_polars(r, concat="strict")
    assert frame["POP"].to_list() == [1, 2] and frame["vintage"].to_list() == [2023, 2022]
    assert to_pandas(r, concat="strict")["state"].tolist() == ["01", "02"]


@pytest.mark.parametrize("convert", ["polars", "pandas"])
def test_strict_names_the_first_difference(convert):
    pytest.importorskip(convert)
    fn = to_polars if convert == "polars" else to_pandas
    a = make_set((measure(0, "POP", "int"), geo(1, "state")), [("1", "01")], ACS23, STATE)
    reordered = make_set((geo(0, "state"), measure(1, "POP", "int")), [("02", "2")], ACS22, STATE)
    retyped = make_set((measure(0, "POP", "float"), geo(1, "state")), [("2.5", "02")], ACS22, STATE)
    with pytest.raises(ConversionError) as info:
        fn(result_of([a, reordered]), concat="strict")
    assert info.value.codes == ("convert.type_mismatch",)
    message = info.value.issues[0].message
    assert "sets 0 and 1" in message and "'POP'" in message and "'state'" in message
    with pytest.raises(ConversionError) as info:
        fn(result_of([a, retyped]), concat="strict")
    message = info.value.issues[0].message
    assert info.value.codes == ("convert.type_mismatch",) and "'POP'" in message and "set 1" in message
    # the same sets stack as a union, and an untyped strict stack ignores the types
    fn(result_of([a, retyped]), concat="strict", typed=False)
    lib = sys.modules[convert]
    override = {"schema_overrides": {"POP": lib.Float64}} if convert == "polars" else {"dtypes": {"POP": "Float64"}}
    assert list(fn(result_of([a, retyped]), concat="strict", **override)["POP"]) == [1.0, 2.5]
    fn(result_of([a, reordered]), concat=True)


@pytest.mark.parametrize("bad", ["yes", 1, 0, None, "STRICT"])
def test_a_bad_concat_is_refused(pl, pd, bad):
    for fn in (to_polars, to_pandas):
        with pytest.raises(ConversionError) as info:
            fn(mixed(), concat=bad)
        assert info.value.codes == ("convert.failed",)


@pytest.mark.parametrize("name", ["typed", "context", "allow_incomplete"])
def test_flags_are_true_or_false(pl, pd, name):
    for fn in (to_polars, to_pandas):
        with pytest.raises(ConversionError) as info:
            fn(mixed(), **{name: 1})
        assert info.value.codes == ("convert.failed",)


def test_bad_set_choices_are_refused_as_the_records_refuse_them(pl, pd):
    for fn in (to_polars, to_pandas):
        for bad in ([3], [0, 0], "0", [True]):
            with pytest.raises(QueryError):
                fn(mixed(), sets=bad)


# --------------------------------------------------------------------------
# Rule 2: types
# --------------------------------------------------------------------------


class _Wrapped:
    """A result whose sets hand out what ``cells`` says for a column,
    otherwise the stored result; and which counts the reads."""

    def __init__(self, result, cells=None):
        self._result = result
        self._cells = cells or {}
        self.reads = []
        self.sets = tuple(_WrappedSet(self, i, s) for i, s in enumerate(result.sets))

    def __getattr__(self, name):
        return getattr(self._result, name)


class _WrappedSet:
    def __init__(self, owner, index, inner):
        self._owner, self._index, self._inner = owner, index, inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def column(self, which, start=0, stop=None, *, typed=False):
        self._owner.reads.append((self._index, which, typed))
        made = self._owner._cells.get((self._index, which))
        if made is not None:
            return made(typed)
        return self._inner.column(which, start, stop, typed=typed)

    def page(self, *args, **kw):
        raise AssertionError("a frame is built column by column, never from pages")

    def batches(self, *args, **kw):
        raise AssertionError("a frame is built column by column, never from batches")


@pytest.mark.parametrize("convert", ["polars", "pandas"])
def test_an_integer_too_large_for_64_bits_is_an_error_never_a_float(convert):
    pytest.importorskip(convert)
    fn = to_polars if convert == "polars" else to_pandas
    r = _Wrapped(mixed(), {(0, 0): lambda typed: (2**63, None, 1) if typed else ("9223372036854775808", None, "1")})
    with pytest.raises(ConversionError) as info:
        fn(r, concat=True)
    assert info.value.codes == ("convert.type_mismatch",) and "'POP'" in info.value.issues[0].message
    frame = fn(r, concat=True, typed=False)  # as text it is kept exactly
    assert list(frame["POP"])[0] == "9223372036854775808"


def test_the_largest_64_bit_integers_are_kept(pl, pd):
    big = (2**63 - 1, -(2**63), None)
    r = _Wrapped(mixed(), {(0, 0): lambda typed: big if typed else tuple(None if v is None else str(v) for v in big)})
    assert to_polars(r, sets=[0])[0]["POP"].to_list() == list(big)
    assert pandas_columns(to_pandas(r, sets=[0])[0], pd)["POP"] == list(big)


# --------------------------------------------------------------------------
# Rule 3: overrides
# --------------------------------------------------------------------------


def test_an_override_wins_over_the_effective_type(pl, pd):
    r = mixed()
    frame = to_polars(r, concat=True, schema_overrides={"POP": pl.Float64, "state": pl.Int64, "vintage_ctx": pl.String})
    assert frame["POP"].dtype == pl.Float64 and frame["POP"].to_list() == [100.0, None, -7.0, 5.0, 6.0]
    assert frame["state"].to_list() == [1, 1, 10, 44, 44] and frame["vintage_ctx"].to_list()[0] == "2023"
    pframe = to_pandas(r, concat=True, dtypes={"POP": "Float64", "state": "Int64", "vintage_ctx": "string"})
    assert str(pframe["POP"].dtype) == "Float64" and pframe["state"].tolist() == [1, 1, 10, 44, 44]
    assert pframe["vintage_ctx"].tolist()[0] == "2023"
    # an override applies with typed=False too
    assert to_polars(r, concat=True, typed=False, schema_overrides={"POP": pl.Int64})["POP"].dtype == pl.Int64


def test_an_override_naming_no_column_is_an_error(pl, pd):
    r = mixed()
    for fn, arg, kind in ((to_polars, "schema_overrides", pl.Int64), (to_pandas, "dtypes", "Int64")):
        with pytest.raises(ConversionError) as info:
            fn(r, **{arg: {"PPO": kind}})
        assert info.value.codes == ("convert.failed",) and "'PPO'" in info.value.issues[0].message
        # a key of the per-set frames is known only to the frames that have it
        fn(r, **{arg: {"EXTRA": kind}})
        with pytest.raises(ConversionError):
            fn(r, sets=[0], **{arg: {"EXTRA": kind}})
        # without context columns there is no context column to override
        with pytest.raises(ConversionError):
            fn(r, context=False, **{arg: {"vintage_ctx": kind}})


def test_an_override_that_is_not_a_type_is_an_error(pl, pd):
    r = mixed()
    for fn, arg in ((to_polars, "schema_overrides"), (to_pandas, "dtypes")):
        for bad in ("not a type at all", 3, {"POP"}):
            with pytest.raises(ConversionError) as info:
                fn(r, **{arg: {"POP": bad}} if not isinstance(bad, set) else {arg: bad})
            assert info.value.codes == ("convert.failed",)
        with pytest.raises(ConversionError):
            fn(r, **{arg: {1: "Int64"}})


@pytest.mark.parametrize("convert", ["polars", "pandas"])
def test_a_cell_the_override_cannot_take_names_column_and_row(convert):
    lib = pytest.importorskip(convert)
    r = mixed()
    if convert == "polars":
        call = lambda kind, **kw: to_polars(r, schema_overrides={"NAME__2": kind}, **kw)  # noqa: E731
        kind = lib.Int64
    else:
        call = lambda kind, **kw: to_pandas(r, dtypes={"NAME__2": kind}, **kw)  # noqa: E731
        kind = "Int64"
    with pytest.raises(ConversionError) as info:
        call(kind, concat=True)
    issue = info.value.issues[0]
    assert info.value.codes == ("convert.type_mismatch",)
    assert "'NAME__2'" in issue.message and "row 0 of set 0" in issue.message and issue.value == "Kent"
    # the second set's rows are counted within that set
    s = make_set((measure(0, "POP", "int"), Column(index=1, name="CODE"), geo(2, "state")),
                 [("1", "7", "01"), ("2", None, "02"), ("3", "x9", "03")], ACS22, STATE)
    t = make_set((measure(0, "POP", "int"), Column(index=1, name="CODE"), geo(2, "state")), [("1", "5", "01")], ACS23, STATE)
    rr = result_of([t, s])
    fn = to_polars if convert == "polars" else to_pandas
    arg = "schema_overrides" if convert == "polars" else "dtypes"
    with pytest.raises(ConversionError) as info:
        fn(rr, concat=True, **{arg: {"CODE": kind}})
    assert "row 2 of set 1" in info.value.issues[0].message and info.value.issues[0].value == "x9"


@pytest.mark.parametrize("kind", ["array", "struct"])
def test_a_type_polars_cannot_make_from_text_is_an_error(pl, kind):
    # an array cannot be cast from text at all; a struct only loosely, with no one cell to blame
    dtype = pl.Array(pl.Int64, 2) if kind == "array" else pl.Struct({"a": pl.Int64})
    with pytest.raises(ConversionError) as info:
        to_polars(mixed(), schema_overrides={"POP": dtype})
    assert info.value.codes == ("convert.type_mismatch",) and "'POP'" in info.value.issues[0].message


def test_overrides_must_be_a_mapping(pl, pd):
    with pytest.raises(ConversionError):
        to_polars(mixed(), schema_overrides=[("POP", pl.Int64)])
    with pytest.raises(ConversionError):
        to_pandas(mixed(), dtypes="Int64")


# --------------------------------------------------------------------------
# A stacked column of types that differ between sets: the view's type
# --------------------------------------------------------------------------


def _view_type(r, name, sets=None):
    (column,) = [c for c in r.view(sets).columns if c.name == name and c.role != "context"]
    return column.effective_type


POLARS_TYPES = {"int": "Int64", "float": "Float64", "string": "String"}
PANDAS_TYPES = {"int": "Int64", "float": "Float64"}


@pytest.mark.parametrize("name", ["MIX", "TXT"])
def test_a_stacked_column_has_the_type_and_cells_the_view_gives_it(pl, pd, name):
    """Integer with float (MIX) and integer with text (TXT): whatever type
    the combined view gives the column, the frames have it, and their cells
    are the records' cells."""
    r = mixes()
    kind = _view_type(r, name)
    want = [rec[name] for rec in r.to_records()]
    assert list(r.view().column(name, typed=True)) == want  # the view's own typed read is the records'
    frame = to_polars(r, concat=True)
    assert str(frame[name].dtype) == POLARS_TYPES[kind] and frame[name].to_list() == want
    pframe = to_pandas(r, concat=True)
    if kind == "string":
        assert isinstance(pframe[name].dtype, pd.StringDtype)
    else:
        assert str(pframe[name].dtype) == PANDAS_TYPES[kind]
    assert pandas_columns(pframe, pd)[name] == want
    # each set alone has its own type; a strict stack refuses the difference
    assert [str(f[name].dtype) for f in to_polars(r)] == [POLARS_TYPES[_view_type(r, name, [k])] for k in (0, 1)]
    with pytest.raises(ConversionError) as info:
        to_polars(r, concat="strict")
    assert info.value.codes == ("convert.type_mismatch",)


class _FloatView:
    """A combined view that gives an integer-with-float column as float (as
    a later version of the view may): its type and its typed cells."""

    def __init__(self, view, name):
        import dataclasses

        self._view = view
        self.columns = tuple(dataclasses.replace(c, effective_type="float") if c.name == name and c.role != "context"
                             else c for c in view.columns)
        self.reads = []

    def __getattr__(self, attr):
        return getattr(self._view, attr)

    def column(self, which, start=0, stop=None, *, typed=False):
        self.reads.append((which, start, stop))
        cells = self._view.column(which, start, stop, typed=False)
        if typed and self.columns[which].effective_type == "float":
            return tuple(None if v is None else float(v) for v in cells)
        return self._view.column(which, start, stop, typed=typed)


def test_the_frame_follows_the_view_when_it_gives_another_type(pl, pd):
    inner = mixes()
    views = []

    class Result(_Wrapped):
        def view(self, sets=None):
            views.append(_FloatView(inner.view(sets), "MIX"))
            return views[-1]

    r = Result(inner)
    assert to_polars(r, concat=True)["MIX"].to_list() == [1.0, None, 2.5]
    assert to_polars(r, concat=True)["MIX"].dtype == pl.Float64
    assert pandas_columns(to_pandas(r, concat=True), pd)["MIX"] == [1.0, None, 2.5]
    # the float set is read from the set itself; the integer set's rows through the view, converted there
    assert views[-1].reads == [(4, 0, 2)]


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_the_real_view_stacks_an_integer_set_with_a_float_set_as_floats(pl, pd, order):
    """The view types integer-with-float as float; the frames follow it,
    the integer set's rows as floats, cell for cell the records'."""
    r = mixes()
    sets = list(order)
    assert _view_type(r, "MIX", sets) == "float"
    want = [rec["MIX"] for rec in r.to_records(sets=sets)]
    assert sorted(x for x in want if x is not None) == [1.0, 2.5]
    assert all(type(x) is float for x in want if x is not None)
    frame = to_polars(r, concat=True, sets=sets)
    assert frame["MIX"].dtype == pl.Float64 and frame["MIX"].to_list() == want
    pframe = to_pandas(r, concat=True, sets=sets)
    assert str(pframe["MIX"].dtype) == "Float64" and pandas_columns(pframe, pd)["MIX"] == want
    # each set alone keeps its own type
    assert [str(f["MIX"].dtype) for f in to_polars(r, sets=sets)] == [("Int64", "Float64")[k] for k in sets]


def test_a_column_the_view_makes_text_keeps_its_sentinels_as_text(pl, pd):
    a = make_set((measure(0, "E", "int"), geo(1, "state")), [("-666666666", "01"), ("5", "02")], ACS23, STATE)
    b = make_set((measure(0, "E", "string"), geo(1, "state")), [("-666666666", "03")], ACS22, STATE)
    c = make_set((measure(0, "E", "float"), geo(1, "state")), [("-666666666", "04")], ACS22, STATE)
    for sets in ([a, b], [a, c]):
        r = result_of(sets)
        kind = _view_type(r, "E")
        records = [rec["E"] for rec in r.to_records()]
        want = [None if (kind in ("int", "float") and v == -666666666) else v for v in records]
        assert to_polars(r, concat=True, sentinels="null")["E"].to_list() == want
        assert pandas_columns(to_pandas(r, concat=True, sentinels="null"), pd)["E"] == want
        if kind == "string":
            assert want[0] == "-666666666"


# --------------------------------------------------------------------------
# Rules 5 and 6: names, keys and codes
# --------------------------------------------------------------------------


@pytest.mark.parametrize("context", [True, False])
@pytest.mark.parametrize("typed", [True, False])
def test_column_names_are_exactly_the_record_keys(pl, pd, context, typed):
    r = mixed()
    want = list(next(r.to_records(context=context, typed=typed)))
    assert to_polars(r, concat=True, context=context, typed=typed).columns == want
    assert list(to_pandas(r, concat=True, context=context, typed=typed).columns) == want
    for k, frame in enumerate(to_polars(r, context=context, typed=typed)):
        records = list(r.to_records(context=context, typed=typed, sets=[k]))
        if records:
            assert frame.columns == list(records[0])
    assert "NAME__2" in want and "vintage" in want
    assert ("vintage_ctx" in want) is context


def test_context_comes_first_and_a_data_column_keeps_its_name(pl):
    frame = to_polars(mixed(), concat=True)
    assert frame.columns[:4] == CONTEXT_KEYS
    assert frame["vintage"].to_list()[0] == "x1" and frame["vintage_ctx"].to_list()[0] == 2023
    assert to_polars(mixed(), concat=True, context=False).columns[0] == "POP"


def test_a_context_name_steps_aside_more_than_once(pl):
    s = make_set((Column(index=0, name="product"), Column(index=1, name="product_ctx"), geo(2, "state")),
                 [("a", "b", "01")], ACS23, STATE)
    frame = to_polars(result_of([s]), concat=True)
    assert frame.columns == ["product_ctx_", "vintage", "sumlev", "desc", "product", "product_ctx", "state"]
    assert frame.columns == list(next(result_of([s]).to_records()))


def test_zero_padded_codes_stay_text(pl, pd):
    r = mixed()
    frame = to_polars(r, concat=True)
    assert frame["state"].to_list() == ["01", "01", "10", "44", "44"]
    assert frame["county"].to_list() == ["001", "010", "003", "007", "009"]
    assert frame["state"].dtype == pl.String and frame["county"].dtype == pl.String
    pframe = to_pandas(r, concat=True)
    assert pframe["state"].tolist() == ["01", "01", "10", "44", "44"] and pframe["county"].tolist()[1] == "010"


# --------------------------------------------------------------------------
# Rule 7: sentinels
# --------------------------------------------------------------------------

CODES = [s.value for s in SENTINELS]


def sentinel_set(product):
    columns = (measure(0, "E", "int"), measure(1, "M", "float"), Column(index=2, name="NOTE"), geo(3, "state"))
    rows = [(str(v), f"{v}.0", str(CODES[0]), f"{k:02d}") for k, v in enumerate(CODES)]
    rows.append(("12", "3.5", "(X)", "99"))
    return make_set(columns, rows, product, STATE)


@pytest.mark.parametrize("convert", ["polars", "pandas"])
def test_sentinels_are_kept_or_made_null_in_the_numbers_of_acs_aggregates(convert):
    pytest.importorskip(convert)
    fn = to_polars if convert == "polars" else to_pandas

    def cols(frame):
        return polars_columns(frame) if convert == "polars" else pandas_columns(frame, sys.modules["pandas"])

    r = result_of([sentinel_set(ACS23)])
    kept = cols(fn(r, concat=True))
    assert kept["E"] == CODES + [12] and kept["M"] == [float(v) for v in CODES] + [3.5]
    nulled = cols(fn(r, concat=True, sentinels="null"))
    assert nulled["E"] == [None] * 6 + [12] and nulled["M"] == [None] * 6 + [3.5]
    assert nulled["NOTE"] == [str(CODES[0])] * 6 + ["(X)"]  # text is never touched
    assert nulled["vintage"] == [2023] * 7
    # untyped columns are text, and text is never touched
    assert cols(fn(r, concat=True, typed=False, sentinels="null"))["E"][0] == str(CODES[0])


@pytest.mark.parametrize("product", [DEC, PUMS])
def test_other_products_have_no_sentinels(pl, pd, product):
    r = result_of([sentinel_set(product)])
    for fn, cols in ((to_polars, polars_columns), (to_pandas, lambda f: pandas_columns(f, pd))):
        frame = cols(fn(r, concat=True, sentinels="null"))
        assert frame["E"] == CODES + [12] and frame["M"] == [float(v) for v in CODES] + [3.5]


def test_stacked_sets_null_only_the_rows_of_a_product_with_sentinels(pl, pd):
    r = result_of([sentinel_set(DEC), sentinel_set(ACS23)])
    frame = to_polars(r, concat=True, sentinels="null")
    assert frame["E"].to_list() == CODES + [12] + [None] * 6 + [12]
    assert frame["M"].to_list() == [float(v) for v in CODES] + [3.5] + [None] * 6 + [3.5]
    pframe = to_pandas(r, concat=True, sentinels="null")
    assert pandas_columns(pframe, pd)["E"] == frame["E"].to_list()
    assert pandas_columns(pframe, pd)["M"] == frame["M"].to_list()


def test_an_override_to_a_number_nulls_sentinels_only_where_the_column_is_numeric(pl, pd):
    columns = (measure(0, "E", "int"), Column(index=1, name="NOTE"), geo(2, "state"))
    rows = [(str(v), str(CODES[0]), f"{k:02d}") for k, v in enumerate(CODES)] + [("12", "4", "99")]
    r = result_of([make_set(columns, rows, ACS23, STATE)])
    frame = to_polars(r, concat=True, sentinels="null", schema_overrides={"E": pl.Float64, "NOTE": pl.Int64})
    assert frame["E"].to_list() == [None] * 6 + [12.0]
    assert frame["NOTE"].to_list()[0] == CODES[0]  # a text column stays as received, whatever its type
    pframe = to_pandas(r, concat=True, sentinels="null", dtypes={"E": "Float64", "NOTE": "Int64"})
    assert pandas_columns(pframe, pd)["E"] == [None] * 6 + [12.0]
    assert pandas_columns(pframe, pd)["NOTE"][0] == CODES[0]


@pytest.mark.parametrize("bad", ["drop", "NULL", None, True])
def test_a_bad_sentinels_argument_is_refused(pl, pd, bad):
    for fn in (to_polars, to_pandas):
        with pytest.raises(ConversionError) as info:
            fn(mixed(), sentinels=bad)
        assert info.value.codes == ("convert.failed",)


# --------------------------------------------------------------------------
# Rule 8: incomplete and closed results
# --------------------------------------------------------------------------


def test_an_incomplete_set_is_converted_only_when_allowed(pl, pd):
    r = result_of([first_set(), second_set()], unresolved=(1,))
    for fn in (to_polars, to_pandas):
        with pytest.raises(IncompleteResultError) as info:
            fn(r)
        assert info.value.codes == ("result.incomplete",) and info.value.result is r
        assert len(fn(r, sets=[0])) == 1  # the complete set alone is fine
        assert len(fn(r, concat=True, allow_incomplete=True)) == 5


def test_a_set_whose_columns_were_never_learned_gives_its_context_only(pl, pd):
    unlearned = StoredSet(target=Target(product=ACS22, level=COUNTY, measures=Variables(names=("B01001_001E",))), columns=None)
    r = result_of([first_set(), unlearned], unresolved=(1,))
    frames = to_polars(r, allow_incomplete=True)
    assert frames[1].height == 0 and frames[1].columns == ["product", "vintage", "sumlev", "desc"]
    assert to_polars(r, concat=True, allow_incomplete=True).height == 3
    assert to_polars(r, concat="strict", allow_incomplete=True).height == 3
    assert len(to_pandas(r, concat=True, allow_incomplete=True)) == 3


def test_without_context_a_set_never_learned_gives_a_frame_without_columns(pl, pd):
    unlearned = StoredSet(target=Target(product=ACS22, level=COUNTY, measures=Variables(names=("B01001_001E",))), columns=None)
    r = result_of([unlearned], unresolved=(0,))
    (frame,) = to_polars(r, context=False, allow_incomplete=True)
    (pframe,) = to_pandas(r, context=False, allow_incomplete=True)
    assert frame.shape == (0, 0) and pframe.shape == (0, 0)
    assert to_polars(r, concat="strict", allow_incomplete=True).columns == ["product", "vintage", "sumlev", "desc"]


def test_a_set_that_hands_out_the_wrong_number_of_cells_is_an_error(pl, pd):
    r = _Wrapped(mixed(), {(0, 0): lambda typed: (1, 2)})
    for fn in (to_polars, to_pandas):
        with pytest.raises(ConversionError) as info:
            fn(r)
        assert info.value.codes == ("convert.failed",) and "'POP'" in info.value.issues[0].message


def test_a_closed_result_is_refused(pl, pd):
    r = mixed()
    r.close()
    for fn in (to_polars, to_pandas):
        with pytest.raises(RunStateError) as info:
            fn(r)
        assert info.value.codes == ("run.bad_state",)


@pytest.mark.parametrize("convert", ["polars", "pandas"])
@pytest.mark.parametrize("after", [1, 6])
def test_a_result_closed_during_the_conversion_returns_no_frame(convert, after):
    pytest.importorskip(convert)
    fn = to_polars if convert == "polars" else to_pandas
    inner = mixed()
    count = {"n": 0}

    def closing(typed, j):
        def read(_typed):
            value = inner.sets[0].column(j, typed=_typed)
            count["n"] += 1
            if count["n"] == after:
                inner.close()
            return value
        return read

    # every data column of the first set closes the result once it has been read ``after`` times in all
    r = _Wrapped(inner, {(0, j): closing(None, j) for j in range(7)})
    with pytest.raises(RunStateError):
        fn(r, concat=True)
    assert count["n"] == after


# --------------------------------------------------------------------------
# Rule 9: reading never changes the result
# --------------------------------------------------------------------------


def _state(r):
    return ([s.n_rows for s in r.sets], [s.state for s in r.sets], r.held_bytes, r.retained_bytes,
            list(r.to_records()))


def test_a_conversion_only_reads(pl, pd):
    r = mixed()
    before = _state(r)
    a1 = to_polars(r, concat=True, sentinels="null")
    p1 = to_pandas(r, concat=True)
    assert _state(r) == before
    p2 = to_pandas(r, concat=True)
    a2 = to_polars(r, concat=True, sentinels="null")
    assert _state(r) == before
    assert a1.equals(a2) and p1.equals(p2)
    assert all(x.equals(y) for x, y in zip(to_polars(r), to_polars(r)))


# --------------------------------------------------------------------------
# Rule 10: cost
# --------------------------------------------------------------------------


@pytest.mark.parametrize("convert", ["polars", "pandas"])
def test_each_column_is_read_once_and_never_as_rows(convert):
    pytest.importorskip(convert)
    fn = to_polars if convert == "polars" else to_pandas
    r = _Wrapped(mixed())
    fn(r, concat=True)
    # every data column of every set with rows once (a number typed, text as
    # received, which is the same); never a page or a batch
    numeric = {(0, 0), (0, 1), (1, 0), (1, 1)}
    assert sorted(r.reads) == sorted([(0, j, (0, j) in numeric) for j in range(7)]
                                     + [(1, j, (1, j) in numeric) for j in range(4)])
    r.reads.clear()
    fn(r, concat=True, typed=False)
    assert all(not typed for _, _, typed in r.reads) and len(r.reads) == 11


class _Cells(list):
    """A column's cells as a set hands them out, which can be watched."""


class _Watched(_Wrapped):
    """A result whose sets hand out their cells in lists it watches: at each
    read it notes the columns whose cells, handed out earlier, are still
    alive."""

    def __init__(self, result):
        super().__init__(result)
        self.alive = {}  # id of a handed-out list -> (name, occurrence) of its column
        self.others_alive = []  # at each read: the other columns with cells still alive
        for s in self.sets:
            s.column = self._reader(s)

    def _reader(self, wrapped):
        def column(which, start=0, stop=None, *, typed=False):
            c = wrapped._inner.columns[which]
            mine = (c.name, c.occurrence)
            gc.collect()  # only cycles; lists dropped by the conversion are freed at once by reference counting
            self.others_alive.append(sorted({v for v in self.alive.values() if v != mine}))
            cells = _Cells(wrapped._inner.column(which, start, stop, typed=typed))
            key = id(cells)
            self.alive[key] = mine
            weakref.finalize(cells, self.alive.pop, key, None)
            return cells
        return column


@pytest.mark.parametrize("convert", ["polars", "pandas"])
@pytest.mark.parametrize("concat", [True, False])
@pytest.mark.parametrize("make", ["mixed", "wide"])
def test_the_cells_of_one_column_at_a_time_are_alive(convert, concat, make):
    """The claim of the cost rule in a form that holds on every system: a
    column is read, made into the frame's column and let go before the next
    column is read, so at most one column's cells (of every stacked set) are
    alive at any time."""
    pytest.importorskip(convert)
    fn = to_polars if convert == "polars" else to_pandas
    base = mixed() if make == "mixed" else _wide(2_000, 6, sets=3)
    r = _Watched(base)
    fn(r, concat=concat, sentinels="null")
    assert len(r.others_alive) == sum(len(s.columns or ()) for s in base.sets if s.n_rows)
    assert all(others == [] for others in r.others_alive), r.others_alive


def _wide(n_rows, n_columns, sets=1):
    columns = tuple(measure(j, f"V{j}", "int") for j in range(n_columns)) + (geo(n_columns, "state"),)
    rows = [tuple(str(i * 7 + j + 100_000) for j in range(n_columns)) + (f"{i % 50:02d}",) for i in range(n_rows)]
    products = (ACS23, ACS22, DEC)
    return result_of([make_set(columns, rows, products[k % 3], STATE, parts=4) for k in range(sets)])


@pytest.mark.parametrize("convert", ["polars", "pandas"])
def test_peak_memory_is_a_small_multiple_of_one_column(convert):
    """A second check of the same claim, in bytes: Python memory at the
    peak of a conversion of 20 columns, beyond the finished frame, stays
    under ten times what reading one column takes (measured: about once).
    A conversion that held every column's cells, or a list of row tuples,
    would take twenty times or more. tracemalloc counts the bytes Python
    asks for, not what an allocator reserves, so the figure moves little
    between systems; the margin covers object sizes that differ between
    Python versions."""
    import tracemalloc

    pytest.importorskip(convert)
    fn = to_polars if convert == "polars" else to_pandas
    r = _wide(20_000, 20)
    fn(r, concat=True)  # warm up imports and caches
    gc.collect()
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
        column = r.sets[0].column(0, typed=True)
        one_column = tracemalloc.get_traced_memory()[1] - base
        del column
        gc.collect()
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
        frame = fn(r, concat=True)
        current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    held = current - base  # the frame's own buffers where the library's memory is traced
    assert len(frame) == 20_000
    assert peak - base - held <= 10 * one_column, (peak - base - held, one_column)


# --------------------------------------------------------------------------
# A missing package
# --------------------------------------------------------------------------


@pytest.mark.parametrize("package, fn", [("polars", to_polars), ("pandas", to_pandas)])
def test_a_missing_package_names_the_extra_to_install(monkeypatch, package, fn):
    monkeypatch.setitem(sys.modules, package, None)  # ``import`` then raises ImportError
    with pytest.raises(ConversionError) as info:
        fn(mixed())
    assert info.value.codes == ("convert.missing_package",)
    assert f'pip install "cendat[{package}]"' in info.value.issues[0].message


def test_the_package_imports_without_polars_or_pandas(monkeypatch):
    for name in ("polars", "pandas"):
        monkeypatch.setitem(sys.modules, name, None)
    for name in [m for m in sys.modules if m == "cendat.convert" or m.startswith("cendat.convert.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.delitem(sys.modules, "cendat.contracts.sentinels", raising=False)
    module = importlib.import_module("cendat.convert")
    assert callable(module.to_polars) and callable(module.to_pandas)
    with pytest.raises(ConversionError) as info:
        module.to_polars(mixed())
    assert info.value.codes == ("convert.missing_package",)


def test_the_package_imports_the_standard_library_and_the_contracts_only():
    """At module level: the standard library, ``cendat.contracts`` and the
    package itself. polars, pandas and numpy only inside a function."""
    import ast
    from pathlib import Path

    import cendat.convert

    optional = {"polars", "pandas", "numpy"}
    stdlib = set(sys.stdlib_module_names)
    paths = sorted(Path(cendat.convert.__file__).parent.glob("*.py"))
    assert {p.name for p in paths} >= {"__init__.py", "_common.py", "_polars.py", "_pandas.py"}
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        inside = {id(n) for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                  for n in ast.walk(f)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    assert node.level == 1, f"{path.name} imports from outside the package"
                    continue
                names = [node.module or ""]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top in optional:
                    assert id(node) in inside, f"{path.name} imports {name} at module level"
                else:
                    assert top in stdlib or name == "cendat.contracts" or name.startswith("cendat.contracts."), \
                        f"{path.name} imports {name}"
