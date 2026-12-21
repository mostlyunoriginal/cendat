"""Inputs a user types or a file supplies end as the library's own errors,
and every limit holds the same way in both directions: what a writer
produces its reader accepts, and a filter's text and JSON forms accept the
same conditions."""

import json
import math
import random

import pytest

from cendat.contracts import (
    Clause,
    Condition,
    Filter,
    LevelRef,
    ProductRef,
    Query,
    QueryError,
    QueryFileError,
    Target,
    Variables,
    load_query,
    parse_condition,
    parse_where,
    save_query,
)
from cendat.contracts import filters as F
from cendat.contracts._json import canonical_json, load_document
from cendat.contracts.catalog import check_search_filters, listing_filters, normalize_years
from cendat.contracts.query import MAX_JSON_BYTES
from cendat.testing import ReferenceHarness

ACS5 = ProductRef(dataset="acs/acs5", vintage=2023)
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))


def small_query():
    return Query(targets=(Target(product=ACS5, level=COUNTY, measures=Variables(names=("B01001_001E",))),),
                 scope=(Clause(where={"state": "10"}),))


# --------------------------------------------------------------------------
# Query files
# --------------------------------------------------------------------------


def test_a_large_valid_query_is_written_so_that_it_can_be_read_back(tmp_path):
    codes = tuple(f"{k:06d}" for k in range(800))
    t = Target(product=ACS5, level=TRACT, measures=Variables(names=("B01001_001E",)))
    q = Query(targets=(t,), scope=tuple(Clause(where={"state": "10", "county": f"{c:03d}", "tract": codes}) for c in range(1, 351)))
    assert len(canonical_json(q.to_json()).encode()) <= MAX_JSON_BYTES < len(json.dumps(q.to_json(), indent=2).encode())
    save_query(q, tmp_path / "big.json")
    assert (tmp_path / "big.json").stat().st_size <= MAX_JSON_BYTES
    assert load_query(tmp_path / "big.json") == q


def test_a_query_that_fits_is_written_indented(tmp_path):
    q = small_query()
    save_query(q, tmp_path / "q.json")
    text = (tmp_path / "q.json").read_text(encoding="utf-8")
    assert text.startswith('{\n  "') and text.endswith("}\n") and load_query(tmp_path / "q.json") == q


@pytest.mark.parametrize("bad", ["a\0b.json", b"a\0b.json", 5, None, ""])
def test_a_path_that_cannot_name_a_file_is_a_query_file_error(tmp_path, bad):
    path = os_join(tmp_path, bad)
    for call in (lambda: load_query(path), lambda: save_query(small_query(), path)):
        with pytest.raises(QueryFileError) as info:
            call()
        assert info.value.codes == ("file.not_found",) and info.value.issues[0].field == "file"


def os_join(folder, bad):
    if isinstance(bad, str) and bad:
        return str(folder / bad)
    if isinstance(bad, bytes):
        return bytes(folder) + b"/" + bad
    return bad


def test_a_query_file_entry_point_given_something_else_is_a_query_error(tmp_path):
    from cendat.contracts import query_to_python

    with pytest.raises(QueryError):
        save_query(small_query().to_json(), tmp_path / "q.json")
    with pytest.raises(QueryError):
        query_to_python("q")


# --------------------------------------------------------------------------
# JSON documents given as mappings or buffers
# --------------------------------------------------------------------------


def test_a_mapping_is_measured_exactly_as_its_compact_json():
    doc = {"a": "\n\n\n\n"}
    size = len(canonical_json(doc).encode())
    assert size == 16
    assert load_document(doc, limit_bytes=size, what="x") == doc
    with pytest.raises(QueryFileError) as info:
        load_document(doc, limit_bytes=14, what="x")
    assert info.value.codes == ("query.too_large",)


def test_the_measure_agrees_with_the_compact_text_for_any_mapping():
    rng = random.Random(5)
    pieces = ["a", '"', "\\", "\n", "\x01", "\x7f", "\u00e9", "\u4e2d", "\U0001f600", " "]

    def text():
        return "".join(rng.choice(pieces) for _ in range(rng.randint(0, 6)))

    def value(depth=0):
        kind = rng.randint(0, 7 if depth < 3 else 4)
        if kind == 0:
            return text()
        if kind == 1:
            return rng.choice([None, True, False])
        if kind == 2:
            return rng.randint(-(10**20), 10**20)
        if kind == 3:
            return rng.choice([0.5, -1e-7, 1e300, 3.0])
        if kind == 4:
            return []
        if kind in (5, 6):
            return [value(depth + 1) for _ in range(rng.randint(0, 3))]
        return {text(): value(depth + 1) for _ in range(rng.randint(0, 3))}

    for _ in range(500):
        doc = {text(): value() for _ in range(rng.randint(0, 4))}
        size = len(canonical_json(doc).encode())
        assert load_document(doc, limit_bytes=size, what="x") == json.loads(canonical_json(doc))
        with pytest.raises(QueryFileError):
            load_document(doc, limit_bytes=size - 1, what="x")


def test_any_memoryview_is_read():
    raw = b'{"a": [1, 2]}'
    spread = bytes(b for ch in raw for b in (ch, 0x5F))
    view = memoryview(spread)[::2]
    assert not view.contiguous
    assert load_document(view, limit_bytes=100, what="x") == {"a": [1, 2]}
    square = memoryview(b'{"b": 1}').cast("B", shape=[2, 4])
    assert load_document(square, limit_bytes=8, what="x") == {"b": 1}
    with pytest.raises(QueryFileError) as info:
        load_document(square, limit_bytes=7, what="x")
    assert info.value.codes == ("query.too_large",)


# --------------------------------------------------------------------------
# Filters
# --------------------------------------------------------------------------


def condition_doc(text_value):
    return {"kind": "condition", "left": {"kind": "column", "name": "A"}, "op": "in",
            "right": {"kind": "constant", "value": [text_value]}}


def outcome(fn):
    try:
        return str(fn())
    except QueryError as exc:
        return exc.codes


@pytest.mark.parametrize("delta", [-1, 0, 1, 8])
def test_text_and_json_accept_the_same_conditions_at_the_length_limit(delta):
    n = F.MAX_CONDITION_LENGTH + delta - len("A in ['']")
    text = "A in ['" + "x" * n + "']"
    assert len(text) == F.MAX_CONDITION_LENGTH + delta
    from_text = outcome(lambda: parse_condition(text))
    from_json = outcome(lambda: Condition.from_json(condition_doc("x" * n)))
    assert from_text == from_json
    assert (from_text == text) == (delta <= 0)


def test_text_and_json_accept_the_same_filters_at_the_total_limit():
    half = F.MAX_WHERE_LENGTH // 2 + 1 - len("A in ['']")
    texts = ["A in ['" + "x" * half + "']", "A in ['" + "y" * half + "']"]
    doc = {"schema": 1, "kind": "filter", "logic": "all", "conditions": [condition_doc("x" * half), condition_doc("y" * half)]}
    assert outcome(lambda: parse_where(texts)) == outcome(lambda: Filter.from_json(doc)) == ("query.bad_filter",)


def test_a_written_form_longer_than_its_source_is_measured_written():
    # "1e5" is written "100000.0": the limit applies to what str() writes
    items = ", ".join(["1e5"] * F.MAX_LIST_ITEMS)
    text = f"A in [{items}]"
    assert len(text) <= F.MAX_CONDITION_LENGTH
    with pytest.raises(QueryError):
        parse_condition(text)


def test_a_list_of_every_allowed_value_can_be_written_and_read_back():
    c = Condition(left=F.ColumnRef(name="A"), op="in", right=F.Constant(value=tuple(range(F.MAX_LIST_ITEMS))))
    assert parse_condition(str(c)) == c == Condition.from_json(c.to_json())


@pytest.mark.parametrize(
    "a, b, op, literal, expected",
    [
        (10**400, 3, ">", 1, True),
        (10**400, 10**399, "==", 10, True),
        (10**400, -(10**399), "<", 0, True),
        (1.5, 10**400, ">", 0, True),
        (1.5, 10**400, "<", 1e-300, True),
        (10**400, 2.0, ">", 1e300, True),
        (math.inf, 10**400, ">", 1, True),
        (math.inf, -(10**400), "<", 0, True),
        (10**400, math.inf, "==", 0, True),
        (math.nan, 10**400, "==", 0, False),
        (10**400, math.nan, "!=", 0, True),
    ],
)
def test_a_ratio_of_numbers_too_large_for_a_float_is_evaluated(a, b, op, literal, expected):
    c = parse_condition(f"A / B {op} {literal!r}")
    assert c.evaluate({"A": a, "B": b}) is expected


def test_a_ratio_too_large_for_a_float_is_tested_against_a_list():
    assert parse_condition("A / B not in [1, 2.5]").evaluate({"A": 10**400, "B": 3})
    assert not parse_condition("A / B in [1, 2.5]").evaluate({"A": 10**400, "B": 3})


# --------------------------------------------------------------------------
# Catalog filters
# --------------------------------------------------------------------------


def test_years_and_products_of_the_wrong_type_are_query_errors():
    for years in (2023.0, [2023.0], [2023, "2023"], "2023"):
        with pytest.raises(QueryError):
            normalize_years(years)
        with pytest.raises(QueryError):
            check_search_filters("products", products=None, years=years, groups=None)
    for products in ([[ACS5]], [ACS5, [ACS5]], [{"dataset": "acs/acs5"}], [ACS5, None]):
        with pytest.raises(QueryError) as info:
            check_search_filters("variables", products=products, years=None, groups=None)
        assert info.value.issues[0].path[0] == "products"


@pytest.mark.parametrize("year", [0, -2023, 10_000, 10**4400, -(10**4400)], ids=["0", "-2023", "10000", "4401 digits", "-4401 digits"])
def test_a_year_outside_1_to_9999_is_a_query_error(year):
    for years in (year, [year], [2023, year]):
        with pytest.raises(QueryError) as info:
            normalize_years(years)
        assert info.value.codes == ("query.bad_value",) and len(info.value.issues[0].value) <= 80
    with pytest.raises(QueryError) as info:
        listing_filters(years=[year])
    assert info.value.codes == ("query.bad_value",)
    assert normalize_years([1, 9999]) == frozenset({1, 9999})


def test_the_reference_catalog_refuses_a_year_of_thousands_of_digits():
    h = ReferenceHarness()
    try:
        with pytest.raises(QueryError) as info:
            h.engine.catalog.search("products", years=[10**4400])
        assert info.value.codes == ("query.bad_value",)
    finally:
        h.close()


def test_the_reference_catalog_refuses_them_before_reading():
    h = ReferenceHarness()
    try:
        cat = h.engine.catalog
        for kw in ({"years": 2023.0}, {"years": [2023.5]}):
            with pytest.raises(QueryError):
                cat.search("products", **kw)
        with pytest.raises(QueryError):
            cat.search("variables", products=[[ACS5]])
        assert [p.ref.vintage for p in cat.search("products", years=iter([2023])).records] == [
            p.ref.vintage for p in cat.search("products", years=[2023]).records
        ]
        assert cat.search("products", years=iter([2023])).filters == cat.search("products", years=[2023]).filters
    finally:
        h.close()


# --------------------------------------------------------------------------
# Every list-like argument is read with a bound
# --------------------------------------------------------------------------


def endless(item, taken, limit):
    """Yields ``item`` for ever, but fails the test once it has yielded a
    few more than ``limit`` + 1 items, so wrong code fails at once instead of
    looping."""
    while True:
        if len(taken) > limit + 5:
            raise AssertionError("took too many")
        taken.append(1)
        yield item


@pytest.mark.parametrize(
    "call, item",
    [
        (lambda values: normalize_years(values), 2023),
        (lambda values: check_search_filters("products", products=None, years=values, groups=None), 2023),
        (lambda values: check_search_filters("variables", products=[ACS5], years=None, groups=values), "B01001"),
        (lambda values: check_search_filters("variables", products=values, years=None, groups=None), ACS5),
    ],
)
def test_an_endless_list_argument_is_refused_after_one_too_many(call, item):
    from cendat.contracts.catalog import MAX_FILTER_VALUES

    taken = []
    with pytest.raises(QueryError) as info:
        call(endless(item, taken, MAX_FILTER_VALUES))
    assert info.value.codes == ("query.bad_value",) and len(taken) == MAX_FILTER_VALUES + 1


def test_the_reference_catalog_refuses_an_endless_list_argument():
    from cendat.contracts.catalog import MAX_FILTER_VALUES

    h = ReferenceHarness()
    try:
        cat = h.engine.catalog
        for kw, item in (({"years": None}, 2023), ({"products": None}, ACS5)):
            taken = []
            name = next(iter(kw))
            kind = "products" if name == "years" else "variables"
            with pytest.raises(QueryError):
                cat.search(kind, **{name: endless(item, taken, MAX_FILTER_VALUES)})
            assert len(taken) == MAX_FILTER_VALUES + 1
    finally:
        h.close()


def test_pattern_checking_and_column_keys_are_public():
    import cendat.contracts as contracts

    assert "pattern_problem" in contracts.__all__ and "column_keys" in contracts.__all__
    assert contracts.pattern_problem("(ab)+") and contracts.pattern_problem("income") is None
    assert contracts.column_keys([("X", 1), ("X", 2), ("X__2", 1)]) == ("X", "X__2_", "X__2")
