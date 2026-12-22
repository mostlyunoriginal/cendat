"""Reading details: typed value labels, clipping a column like a page,
batches over any iterable of columns, where a view's column metadata came
from, and telling absent columns, nulls and unlearned schemas apart."""

import pytest

from cendat.contracts import Column, QueryError, Target, Variables
from cendat.engine.store import Segment, StoredSet

from .helpers import ACS5, COUNTY
from .test_store import make_set, result_of

# --------------------------------------------------------------------------
# Typed value labels
# --------------------------------------------------------------------------


def agep(effective="int", labels=None):
    return Column(index=0, name="AGEP", declared_type="int", effective_type=effective,
                  value_labels=labels if labels is not None else {"00": "Under 1 year", "1": "1 year", "b": "N/A (blank)"})


def test_a_numeric_column_finds_labels_by_number():
    c = agep()
    assert c.label_for(0) == "Under 1 year" and c.label_for(0.0) == "Under 1 year" and c.label_for(1) == "1 year"
    assert c.label_for("00") == "Under 1 year" and c.label_for("b") == "N/A (blank)"
    assert c.label_for("0") is None and c.label_for(2) is None and c.label_for(True) is None and c.label_for(None) is None
    rate = Column(index=0, name="RATE", declared_type="float", effective_type="float", value_labels={"1.50": "one and a half", "x": "?"})
    assert rate.label_for(1.5) == "one and a half"


def test_a_text_column_finds_labels_by_code_only():
    c = agep(effective="string")
    assert c.label_for("00") == "Under 1 year" and c.label_for(0) is None


def test_codes_meaning_one_number_must_agree_or_the_lookup_says_so():
    same = agep(labels={"0": "zero", "00": "zero", "000": "zero"})
    assert same.label_for(0) == "zero"
    differ = agep(labels={"0": "zero", "00": "Under 1 year"})
    with pytest.raises(QueryError) as info:
        differ.label_for(0)
    assert info.value.codes == ("query.bad_value",) and "'0', '00'" in str(info.value)
    assert differ.labels["00"] == "Under 1 year"  # still reachable by raw code


# --------------------------------------------------------------------------
# column() clips as page() does; batches() takes any iterable
# --------------------------------------------------------------------------


def test_column_with_no_stop_is_empty_from_the_end_on():
    s = make_set()
    v = result_of([make_set()]).view()
    for reader in (s, v):
        assert reader.column(0, reader.n_rows) == () and reader.column(0, reader.n_rows + 5) == ()
        assert len(reader.column(0, 2)) == reader.n_rows - 2
        assert reader.column(0, 99, 120) == ()
        for bad in ((5, 3), (-1, None), (0, -1)):
            with pytest.raises(QueryError):
                reader.column(0, *bad)
            if bad[1] is not None:
                with pytest.raises(QueryError):
                    reader.page(*bad)


def test_batches_take_any_iterable_of_columns_once():
    s = make_set()
    v = result_of([make_set()]).view()
    for reader, names in ((s, ("POP", "county")), (v, ("POP", "county"))):
        pages = list(reader.batches(3, columns=(n for n in names)))
        assert [len(p) for p in pages] == [3, 3, 1]
        assert all([c.name for c in p.columns] == list(names) for p in pages)
        with pytest.raises(QueryError):
            list(reader.batches(3, columns=b"POP"))


# --------------------------------------------------------------------------
# Where a view's column metadata came from
# --------------------------------------------------------------------------


def labelled_set(vintage, label, value_labels=None):
    product = ACS5.__class__(dataset="acs/acs5", vintage=vintage)
    cols = (
        Column(index=0, name="POP", declared_type="int", effective_type="int", label=label, concept="People", group="B01001",
               value_labels=value_labels or {}),
        Column(index=1, name="state", role="geography"),
    )
    seg = Segment.from_rows([("5", "10"), ("6", "44")], range(2), partition="p000001", work="w000001")
    return StoredSet(target=Target(product=product, level=COUNTY, measures=Variables(names=("POP",))), columns=cols, segments=[seg])


def test_a_view_says_where_stacked_sets_disagree_about_a_column():
    a = labelled_set(2022, "Total population", {"-1": "none"})
    b = labelled_set(2023, "Estimate!!Total", {"-1": "no value"})
    v = result_of([a, b]).view()
    pop = v.columns[4]
    assert pop.name == "POP" and pop.conflicts == ("label", "value_labels")
    assert pop.label is None and pop.value_labels == () and pop.concept == "People" and pop.group == "B01001"
    sources = v.column_sources("POP")
    assert [(i, c.label) for i, c in sources] == [(0, "Total population"), (1, "Estimate!!Total")]
    assert v.column_sources(0) == ((0, None), (1, None))


def test_a_view_of_sets_that_agree_keeps_their_metadata():
    v = result_of([labelled_set(2022, "Total"), labelled_set(2023, "Total")]).view()
    assert v.columns[4].label == "Total" and v.columns[4].conflicts == ()


# --------------------------------------------------------------------------
# Unlearned schemas, empty sets, absent columns and nulls
# --------------------------------------------------------------------------


def test_readers_tell_an_absent_column_from_a_null_and_an_unlearned_schema_from_an_empty_set():
    with_null = StoredSet(
        target=make_set().target,
        columns=make_set().columns,
        segments=[Segment.from_rows([("100", None, "C", "0500000US10001", "C", "10", "001")], range(7), partition="p000001", work="w000001")],
    )
    other = labelled_set(2022, "Total")
    unlearned = StoredSet(target=make_set().target, columns=None)
    empty = StoredSet(target=make_set().target, columns=make_set().columns)
    assert not unlearned.schema_learned and empty.schema_learned and empty.n_rows == 0
    with pytest.raises(QueryError):
        unlearned.page(0, 1)
    assert len(empty.page(0, 1)) == 0
    r = result_of([with_null, other, unlearned, empty])
    v = r.view()
    assert v.unlearned_sets == (2,)
    rate = [c.name for c in v.columns].index("RATE")
    assert v.column(rate) == (None, None, None)  # a null, then two absent cells
    assert v.present(rate) == (True, False, False)
    assert v.present("POP", 0, 3) == (True, True, True) and v.present(0) == (True, True, True)
    assert [c is None for _, c in v.column_sources("RATE")] == [False, True, True, False]
    assert v.present(rate, 5) == ()


def test_stacked_page_guards_its_result_once_even_if_closed_after_admission(monkeypatch):
    from contextlib import contextmanager

    from cendat.contracts import RunStateError

    with result_of([make_set(), make_set()]) as result:
        view = result.view()
        read = result._reading

        @contextmanager
        def close_after_admission():
            with read():
                result.close()
                yield

        monkeypatch.setattr(result, "_reading", close_after_admission)
        assert len(view.page(0, 14)) == 14
        assert result.retained_bytes == 0
        with pytest.raises(RunStateError):
            view.page(0, 1)


def test_direct_partition_lookup_cannot_rebuild_an_index_after_close():
    from cendat.contracts import RunStateError

    with result_of([make_set()]) as result:
        assert result.segments_of("p000001")
    assert result._segment_index is None
    with pytest.raises(RunStateError):
        result.segments_of("p000001")
    assert result._segment_index is None
