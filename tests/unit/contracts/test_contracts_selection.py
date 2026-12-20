"""The selection: invariants, pure operations, compile, and back from a query."""

import pytest
from .contracts_helpers import ACS1, ACS5, COUNTY, STATE, TRACT, query, target

from cendat.contracts import (
    NATION,
    Clause,
    Group,
    Options,
    ProductRef,
    Query,
    QueryError,
    QueryFileError,
    Selection,
    SelectionError,
    Variables,
    is_editable,
    selection_from_query,
)

SCOPE = (Clause(where={"state": "10"}),)


def codes_of(error):
    return [i.code for i in error.issues]


def base():
    return (
        Selection()
        .with_years([2023, 2023])
        .with_products([ACS5, ACS1, ACS5])
        .with_levels([(ACS5, COUNTY), (ACS1, COUNTY), (ACS5, TRACT)])
    )


def test_entries_are_unique_and_keep_order():
    s = base()
    assert s.years == (2023,)
    assert s.products == (ACS5, ACS1)
    assert s.levels == ((ACS5, COUNTY), (ACS1, COUNTY), (ACS5, TRACT))


def test_selection_is_immutable_and_operations_return_new_values():
    s = Selection()
    t = s.with_products([ACS5])
    assert s.products == () and t.products == (ACS5,)


def test_with_products_drops_only_what_belonged_to_products_no_longer_selected():
    s = base().with_variables([(ACS5, "B01001_001E"), (ACS1, "B01001_002E")])
    t = s.with_products([ACS1])
    assert t.levels == ((ACS1, COUNTY),)
    assert t.variables == ((ACS1, "B01001_002E"),)
    assert t.request == "variables"


def test_with_groups_drops_variables_and_sets_mode():
    s = base().with_variables([(ACS5, "B01001_001E")]).with_groups([(ACS5, "B01001")])
    assert s.variables == () and s.request == "groups" and s.groups == ((ACS5, "B01001"),)


def test_with_variables_keeps_groups_as_filter():
    s = base().with_groups([(ACS5, "B01001")]).with_variables([(ACS5, "B01001_001E")])
    assert s.groups == ((ACS5, "B01001"),) and s.request == "variables"


def test_with_scope_and_options_and_years():
    s = base().with_scope(SCOPE).with_options(Options(names=True)).with_years([2022])
    assert s.scope == SCOPE and s.options.names and s.years == (2022,)
    assert s.levels == base().levels
    assert s.with_scope(None).scope is None


def test_entries_for_unselected_products_are_refused():
    with pytest.raises(SelectionError) as info:
        Selection(products=(ACS5,), levels=((ACS1, COUNTY),))
    assert codes_of(info.value) == ["selection.product_not_selected"]
    assert info.value.issues[0].product == ACS1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"years": (1800,)},
        {"years": 2023},
        {"products": ("acs/acs5@2023",)},
        {"products": (ACS5,), "levels": ((ACS5, "county"),)},
        {"products": (ACS5,), "groups": ((ACS5, 5),)},
        {"request": "both"},
        {"products": (ACS5,), "variables": ((ACS5, "X"),), "request": "groups"},
        {"products": (ACS5,), "groups": ((ACS5, "X"),)},
        {"scope": ()},
        {"scope": ("us",)},
        {"options": None},
        {"schema": 2},
    ],
)
def test_selection_shape_checks(kwargs):
    with pytest.raises(QueryError):
        Selection(**kwargs)


def test_compile_variables_mode_orders_targets_by_product_then_level():
    s = base().with_variables([(ACS5, "A1"), (ACS5, "A2"), (ACS1, "B1")]).with_scope(SCOPE)
    q = s.compile()
    assert [(t.product, t.level, t.measures) for t in q.targets] == [
        (ACS5, COUNTY, Variables(names=("A1", "A2"))),
        (ACS5, TRACT, Variables(names=("A1", "A2"))),
        (ACS1, COUNTY, Variables(names=("B1",))),
    ]
    assert q.scope == SCOPE


def test_compile_groups_mode_one_target_per_group():
    s = base().with_groups([(ACS5, "B01001"), (ACS5, "B01002"), (ACS1, "B01001")])
    q = s.compile(scope=NATION, options=Options(names=True))
    assert [(t.product, t.level, t.measures) for t in q.targets] == [
        (ACS5, COUNTY, Group(name="B01001")),
        (ACS5, COUNTY, Group(name="B01002")),
        (ACS5, TRACT, Group(name="B01001")),
        (ACS5, TRACT, Group(name="B01002")),
        (ACS1, COUNTY, Group(name="B01001")),
    ]
    assert q.scope == NATION and q.options.names


def test_a_product_never_falls_back_to_its_whole_group():
    # In variables mode, a product with groups but no variables asks for nothing.
    s = base().with_groups([(ACS5, "B01001"), (ACS1, "B01001")]).with_variables([(ACS5, "A1")])
    with pytest.raises(SelectionError) as info:
        s.compile(scope=NATION)
    assert codes_of(info.value) == ["selection.no_measures"]
    assert info.value.issues[0].product == ACS1


def test_compile_reports_every_gap():
    with pytest.raises(SelectionError) as info:
        Selection().compile()
    assert codes_of(info.value) == ["selection.no_products", "selection.no_scope"]

    s = Selection(products=(ACS5, ACS1), levels=((ACS5, COUNTY),))
    with pytest.raises(SelectionError) as info:
        s.compile()
    assert codes_of(info.value) == [
        "selection.no_measures",
        "selection.no_levels",
        "selection.no_measures",
        "selection.no_scope",
    ]
    assert [i.product for i in info.value.issues[:3]] == [ACS5, ACS1, ACS1]


def test_a_selection_refuses_bad_names_before_compiling():
    with pytest.raises(QueryError) as info:
        base().with_variables([(ACS5, "bad name"), (ACS1, "B1")])
    assert codes_of(info.value) == ["query.bad_name"]


# Back from a query ----------------------------------------------------


def test_selection_from_query_round_trips():
    s = base().with_variables([(ACS5, "A1"), (ACS1, "B1")]).with_scope(SCOPE).with_options(Options(names=True))
    q = s.compile()
    back = selection_from_query(q)
    assert back.compile() == q
    assert back.scope == SCOPE and back.options == q.options
    g = base().with_groups([(ACS5, "B01001"), (ACS1, "B01001")]).compile(scope=NATION)
    assert selection_from_query(g).compile() == g
    assert is_editable(q) and is_editable(g)


@pytest.mark.parametrize(
    "targets",
    [
        # different variables for two levels of one product
        (target(level=COUNTY, names=("A",)), target(level=TRACT, names=("B",))),
        # a group and a variable list side by side
        (target(level=COUNTY, names=("A",)), target(level=TRACT, group="B01001")),
        # an order compiling would not produce
        (target(product=ACS5, level=COUNTY), target(product=ACS1, level=COUNTY), target(product=ACS5, level=TRACT)),
        # groups that do not form every level x group combination
        (target(level=COUNTY, group="G1"), target(level=TRACT, group="G2")),
    ],
)
def test_selection_from_query_refuses_what_a_selection_cannot_say(targets):
    q = query(*targets)
    with pytest.raises(SelectionError) as info:
        selection_from_query(q)
    assert codes_of(info.value) == ["selection.not_editable"]
    assert not is_editable(q)


def test_selection_from_query_needs_a_query():
    with pytest.raises(QueryError):
        selection_from_query("query")


# JSON ----------------------------------------------------------------


def test_selection_json_round_trip():
    s = base().with_groups([(ACS5, "B01001")]).with_scope(SCOPE).with_options(Options(geoids=True))
    doc = s.to_json()
    assert Selection.from_json(doc) == s
    assert Selection.from_json(Selection().to_json()) == Selection()
    assert s.digest() == Selection.from_json(doc).digest()
    assert doc["scope"][0]["where"] == {"state": ["10"]}


@pytest.mark.parametrize(
    "mutate, code",
    [
        (lambda d: d.update(extra=1), "file.unknown_field"),
        (lambda d: d.update(schema=9), "file.newer_schema"),
        (lambda d: d["levels"][0].update(note=1), "file.unknown_field"),
        (lambda d: d["levels"].append({"product": {"dataset": "x", "vintage": 2020}, "level": {"name": "state", "sumlev": None, "requires": []}}), "selection.product_not_selected"),
        (lambda d: d.update(request="all"), "query.bad_value"),
        (lambda d: d.update(years=["2023"]), "file.malformed"),
        (lambda d: d["groups"].append({"product": {"dataset": "acs/acs5", "vintage": 2023}}), "file.missing_field"),
    ],
)
def test_selection_from_json_rejects(mutate, code):
    doc = base().with_groups([(ACS5, "B01001")]).to_json()
    mutate(doc)
    with pytest.raises(QueryFileError) as info:
        Selection.from_json(doc)
    assert code in codes_of(info.value)


def test_selection_from_json_rejects_non_object():
    with pytest.raises(QueryFileError):
        Selection.from_json("[]")
    with pytest.raises(QueryFileError):
        Selection.from_json({"schema": 1, "products": 5})


def test_digest_differs_from_query_digest_for_different_documents():
    q = base().with_variables([(ACS5, "A1"), (ACS1, "B1")]).compile(scope=SCOPE)
    assert isinstance(q, Query)
    assert selection_from_query(q).digest() != q.digest()
    assert ProductRef(dataset="acs/acs5", vintage=2023) == ACS5
    assert STATE.name == "state"
