"""The where grammar: parsing, rendering, type checks and evaluation."""

import pytest

from cendat.contracts import (
    ColumnRef,
    Condition,
    Constant,
    ConversionError,
    Filter,
    QueryError,
    Ratio,
    parse_condition,
    parse_where,
)


@pytest.mark.parametrize(
    "text, left, op, right",
    [
        ("AGEP > 17", ColumnRef(name="AGEP"), ">", Constant(value=17)),
        ("  AGEP>=17  ", ColumnRef(name="AGEP"), ">=", Constant(value=17)),
        ("AGEP <= -1_000", ColumnRef(name="AGEP"), "<=", Constant(value=-1000)),
        ("AGEP == +5", ColumnRef(name="AGEP"), "==", Constant(value=5)),
        ("X != 2.5e3", ColumnRef(name="X"), "!=", Constant(value=2500.0)),
        ("X < .5", ColumnRef(name="X"), "<", Constant(value=0.5)),
        ("X < 5.", ColumnRef(name="X"), "<", Constant(value=5.0)),
        ("X == 0", ColumnRef(name="X"), "==", Constant(value=0)),
        ("NAME == 'Kent County, Delaware'", ColumnRef(name="NAME"), "==", Constant(value="Kent County, Delaware")),
        ('NAME == "it\'s"', ColumnRef(name="NAME"), "==", Constant(value="it's")),
        ("NAME == 'a\\'b\\\\c\\n'", ColumnRef(name="NAME"), "==", Constant(value="a'b\\c\n")),
        ("ST in [10, 44]", ColumnRef(name="ST"), "in", Constant(value=(10, 44))),
        ("ST not in ('10', '44',)", ColumnRef(name="ST"), "not in", Constant(value=("10", "44"))),
        ("ST in (10,)", ColumnRef(name="ST"), "in", Constant(value=(10,))),
        ("ST in []", ColumnRef(name="ST"), "in", Constant(value=())),
        ("'CDP' not in NAME", Constant(value="CDP"), "not in", ColumnRef(name="NAME")),
        ("'CDP' in NAME", Constant(value="CDP"), "in", ColumnRef(name="NAME")),
        ("17 < AGEP", Constant(value=17), "<", ColumnRef(name="AGEP")),
        (
            "B01001_002E / B01001_001E >= 0.5",
            Ratio(numerator=ColumnRef(name="B01001_002E"), denominator=ColumnRef(name="B01001_001E")),
            ">=",
            Constant(value=0.5),
        ),
        ("A/B in [1, 2]", Ratio(numerator=ColumnRef(name="A"), denominator=ColumnRef(name="B")), "in", Constant(value=(1, 2))),
        ("2020_POP > 5", ColumnRef(name="2020_POP"), ">", Constant(value=5)),
        ("001E > 5", ColumnRef(name="001E"), ">", Constant(value=5)),
        ("notes == 'x'", ColumnRef(name="notes"), "==", Constant(value="x")),
        ("index in [1]", ColumnRef(name="index"), "in", Constant(value=(1,))),
        ("X in (5)", None, None, None),  # (5) is 5, so this is refused below
    ],
)
def test_parse_condition(text, left, op, right):
    if left is None:
        with pytest.raises(QueryError):
            parse_condition(text)
        return
    c = parse_condition(text)
    assert (c.left, c.op, c.right) == (left, op, right)
    assert parse_condition(str(c)) == c  # rendering parses back to the same tree


@pytest.mark.parametrize(
    "text",
    [
        "",
        "AGEP",
        "AGEP >",
        "AGEP = 17",
        "AGEP > 17 extra",
        "AGEP > 1 and B < 2",
        "17 > 18",
        "A > B",
        "A / B > C",
        "10 / A > 1",
        "A / 5 > 1",
        "A / B > 'x'",
        "A / B in ['x']",
        "AGEP in 5",
        "AGEP in 'abc'",
        "AGEP > [1, 2]",
        "[1] in NAME",
        "10 in NAME",
        "AGEP not 5",
        "AGEP > 017",
        "X == 000",
        "X == 00",
        "X == 0_0",
        "X == 00.5",
        "AGEP > 1e999",
        "AGEP > 0x10",
        "AGEP > True",
        "AGEP > None",
        "NAME == 'unterminated",
        "NAME == 'bad \\q escape'",
        "NAME == 'two\nlines'",
        "NAME == b'x'",
        "NAME == f'x'",
        "AGEP > -'x'",
        "AGEP > -",
        "AGEP in [1 2]",
        "AGEP in [[1]]",
        "AGEP in [1,",
        "__import__('os').system('x') == 1",
        "AGEP > 1; import os",
        "AGEP > 1_",
        "AGEP @ 1",
        "AGEP > (1, 2)",
    ],
)
def test_parse_condition_rejects(text):
    with pytest.raises(QueryError) as info:
        parse_condition(text)
    assert info.value.codes == ("query.bad_filter",)


def test_parse_condition_limits_and_types():
    with pytest.raises(QueryError):
        parse_condition(5)
    with pytest.raises(QueryError):
        parse_condition("A > " + "1" * 10_001)


def test_parse_where_joins_and_reports_every_problem():
    f = parse_where(["AGEP > 17", "'CDP' not in NAME"], logic="any")
    assert f.logic == "any" and len(f.conditions) == 2
    assert f.columns() == ("AGEP", "NAME")
    assert parse_where("AGEP > 17", logic=all).logic == "all"
    assert parse_where("AGEP > 17", logic=any).logic == "any"
    assert str(f) == "(AGEP > 17) or ('CDP' not in NAME)"
    with pytest.raises(QueryError) as info:
        parse_where(["AGEP > 17", "bad", "X = 1"], logic="some")
    assert [i.path for i in info.value.issues] == [("where", 1), ("where", 2), ("logic",)]
    with pytest.raises(QueryError):
        parse_where(5)


def test_tree_constructors_validate():
    with pytest.raises(QueryError):
        ColumnRef(name="")
    with pytest.raises(QueryError):
        ColumnRef(name="tab\there")
    with pytest.raises(QueryError):
        Ratio(numerator="A", denominator=ColumnRef(name="B"))
    with pytest.raises(QueryError):
        Constant(value=float("nan"))
    with pytest.raises(QueryError):
        Constant(value=True)
    with pytest.raises(QueryError):
        Constant(value=[1, [2]])
    assert Constant(value=[1, "a"]).value == (1, "a")
    with pytest.raises(QueryError):
        Condition(left=ColumnRef(name="A"), op="~", right=Constant(value=1))
    with pytest.raises(QueryError):
        Condition(left=Constant(value=(1,)), op="==", right=ColumnRef(name="A"))
    with pytest.raises(QueryError):
        Filter(conditions=("A > 1",))
    assert Filter(conditions=parse_condition("A > 1")).conditions[0].op == ">"


# Evaluation ----------------------------------------------------------------


def ev(text, **row):
    return parse_condition(text).evaluate(row)


def test_comparisons():
    assert ev("AGEP > 17", AGEP=18) and not ev("AGEP > 17", AGEP=17)
    assert ev("17 < AGEP", AGEP=18) and not ev("17 < AGEP", AGEP=3)
    assert ev("X == 1", X=1.0)
    assert ev("NAME >= 'B'", NAME="C")
    assert ev("ST in [10, 44]", ST=44) and ev("ST not in [10, 44]", ST=1)
    assert ev("ST in ['10']", ST="10")
    assert ev("'CDP' in NAME", NAME="Dover CDP") and ev("'CDP' not in NAME", NAME="Dover city")


def test_nulls_never_satisfy():
    for text in ("A > 1", "A != 1", "A not in [1]", "A in [1]", "'x' not in A", "1 != A", "A / B > 0", "B / A > 0"):
        assert not ev(text, A=None, B=1)


def test_ratio_by_zero_or_null_is_false():
    assert ev("A / B > 0.5", A=3, B=4)
    assert not ev("A / B > 0.5", A=3, B=0)
    assert not ev("A / B > 0.5", A=3, B=None)
    assert not ev("A / B < 0.5", A=0, B=0)
    assert ev("A / B in [0.5]", A=1, B=2)


def test_text_compared_with_a_number_is_a_conversion_error():
    for text, row in [
        ("A > 1", {"A": "5"}),
        ("A == '5'", {"A": 5}),
        ("1 < A", {"A": "5"}),
        ("A in [1, 2]", {"A": "1"}),
        ("A in ['1', 2]", {"A": "1"}),
        ("'x' in A", {"A": 5}),
        ("A / B > 1", {"A": "5", "B": 1}),
    ]:
        with pytest.raises(ConversionError) as info:
            parse_condition(text).evaluate(row)
        assert info.value.codes == ("convert.type_mismatch",)


def test_evaluate_needs_the_column_and_plain_values():
    with pytest.raises(ConversionError) as info:
        ev("A > 1", B=2)
    assert info.value.codes == ("convert.failed",)
    with pytest.raises(ConversionError):
        ev("A > 1", A=[1])
    with pytest.raises(ConversionError):
        ev("A > 1", A=True)


def test_check_types_before_any_row():
    f = parse_where(["AGEP > 17", "'CDP' not in NAME", "A / B > 1", "ST in ['10']"])
    f.check_types({"AGEP": "int", "NAME": "string", "A": "float", "B": "int", "ST": "string"})
    f.check_types({})  # unknown columns are skipped
    for types in (
        {"AGEP": "string"},
        {"NAME": "int"},
        {"A": "string"},
        {"ST": "int"},
    ):
        with pytest.raises(ConversionError):
            f.check_types(types)


def test_filter_logic():
    f_all = parse_where(["A > 1", "B > 1"])
    f_any = parse_where(["A > 1", "B > 1"], logic="any")
    row = {"A": 2, "B": 0}
    assert not f_all.evaluate(row) and f_any.evaluate(row)
    assert Filter(conditions=()).evaluate({}) and Filter(conditions=(), logic="any").evaluate({})



# Issue fields -----------------------------------------------------------------


def test_filter_issues_use_the_where_field():
    with pytest.raises(QueryError) as info:
        parse_where(["A > 1", "bad"])
    assert info.value.issues[0].field == "where" and info.value.issues[0].path == ("where", 1)
    with pytest.raises(QueryError) as info:
        parse_condition("bad")
    assert info.value.issues[0].field == "where"


# Rendering round trip ------------------------------------------------------------

ROUND_TRIP_TEXT = [
    "it's",
    'say "hi"',
    "both ' and \"",
    "back\\slash",
    "tab\there",
    "new\nline",
    "carriage\rreturn",
    "\x00nul and \x07bell and \x1b esc",
    "\u00e9t\u00e9 \u2603 \U0001f600",
    "\\n is not a newline",
    "",
    " spaces ",
]
ROUND_TRIP_NUMBERS = [0, -0.0, 1, -1, 17, 10**30, 0.5, -2.5e-7, 1e16, 1.7976931348623157e308, 5e-324, 123.456, -1_000]


@pytest.mark.parametrize("text", ROUND_TRIP_TEXT)
def test_text_literals_round_trip(text):
    for c in (
        Condition(left=ColumnRef(name="NAME"), op="==", right=Constant(value=text)),
        Condition(left=Constant(value=text), op="not in", right=ColumnRef(name="NAME")),
        Condition(left=ColumnRef(name="NAME"), op="in", right=Constant(value=(text, "x", 1))),
    ):
        assert parse_condition(str(c)) == c


@pytest.mark.parametrize("number", ROUND_TRIP_NUMBERS)
def test_number_literals_round_trip(number):
    for c in (
        Condition(left=ColumnRef(name="X"), op=">=", right=Constant(value=number)),
        Condition(left=Constant(value=number), op="!=", right=ColumnRef(name="X")),
        Condition(left=Ratio(numerator=ColumnRef(name="A"), denominator=ColumnRef(name="B")), op="in", right=Constant(value=(number,))),
    ):
        back = parse_condition(str(c))
        assert back == c
        assert type(back.right.value if isinstance(back.right, Constant) else back.left.value) is type(c.right.value if isinstance(c.right, Constant) else c.left.value)


def test_every_parsed_form_renders_back_to_an_equal_tree():
    import random

    rng = random.Random(20261219)
    alphabet = "abcXYZ019 '\"\\\t\n\r\x00\u00e9\u2603,[]()/<>=!"
    for _ in range(2000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12)))
        number = rng.choice([rng.randint(-10**6, 10**6), rng.uniform(-1e6, 1e6), rng.random() * 10 ** rng.randint(-300, 300)])
        op = rng.choice(["==", "!=", "<", ">", "<=", ">="])
        for c in (
            Condition(left=ColumnRef(name="C1"), op=op, right=Constant(value=rng.choice([text, number]))),
            Condition(left=Constant(value=text), op=rng.choice(["in", "not in"]), right=ColumnRef(name="NAME")),
            Condition(left=ColumnRef(name="C1"), op="not in", right=Constant(value=(text, number))),
        ):
            assert parse_condition(str(c)) == c


@pytest.mark.parametrize("text", ["AGEP > 17", "'CDP' not in NAME", "A / B >= 0.5", "ST in ('10', 44,)", "X == 'a\\tb'", "X in []"])
def test_parsed_text_round_trips(text):
    c = parse_condition(text)
    assert parse_condition(str(c)) == c


# JSON ------------------------------------------------------------------------------

import json  # noqa: E402

from cendat.contracts import QueryFileError  # noqa: E402

ROWS = [
    {"AGEP": 30, "NAME": "Dover CDP", "A": 1, "B": 2, "ST": "10"},
    {"AGEP": 10, "NAME": "Dover city", "A": 1, "B": 0, "ST": "44"},
    {"AGEP": None, "NAME": None, "A": None, "B": None, "ST": None},
]


def test_filter_json_round_trip_evaluates_identically():
    f = parse_where(["AGEP > 17", "'CDP' not in NAME", "A / B >= 0.5", "ST in ['10', '44']", "-1.5e-3 < AGEP"], logic="any")
    doc = f.to_json()
    assert json.loads(json.dumps(doc)) == doc
    assert doc["kind"] == "filter" and doc["logic"] == "any"
    assert doc["conditions"][2]["left"] == {"kind": "ratio", "numerator": "A", "denominator": "B"}
    assert doc["conditions"][3]["right"] == {"kind": "constant", "value": ["10", "44"]}
    for data in (doc, json.dumps(doc), json.dumps(doc).encode()):
        back = Filter.from_json(data)
        assert back == f
        assert [back.evaluate(r) for r in ROWS] == [f.evaluate(r) for r in ROWS]
    c = f.conditions[0]
    assert Condition.from_json(c.to_json()) == c
    assert Condition.from_json(json.dumps(c.to_json())) == c


def test_constant_kinds_survive_json():
    for value in (1, 1.0, -0.0, "1", (1, 1.0, "1"), ()):
        c = Condition(left=ColumnRef(name="X"), op="in" if isinstance(value, tuple) else "==", right=Constant(value=value))
        back = Condition.from_json(json.dumps(c.to_json()))
        assert back == c and type(back.right.value) is type(value)
        if isinstance(value, tuple):
            assert [type(v) for v in back.right.value] == [type(v) for v in value]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(extra=1),
        lambda d: d.update(schema=2),
        lambda d: d.pop("schema"),
        lambda d: d.update(kind="condition"),
        lambda d: d.update(logic="most"),
        lambda d: d.update(conditions={}),
        lambda d: d["conditions"][0].update(op="~"),
        lambda d: d["conditions"][0].update(note="x"),
        lambda d: d["conditions"][0].pop("right"),
        lambda d: d["conditions"][0]["left"].update(kind="code"),
        lambda d: d["conditions"][0]["left"].update(name="line\nbreak"),
        lambda d: d["conditions"][0]["right"].update(value=True),
        lambda d: d["conditions"][0]["right"].update(value=None),
        lambda d: d["conditions"][0]["right"].update(value=[[1]]),
        lambda d: d["conditions"][0]["right"].update(value={"a": 1}),
        lambda d: d["conditions"][0].update(left={"kind": "constant", "value": 1}),
        lambda d: d["conditions"][0].update(left={"kind": "ratio", "numerator": "A"}),
        lambda d: d["conditions"][0].update(left="AGEP"),
    ],
)
def test_filter_from_json_rejects_untrusted_input(mutate):
    doc = parse_where(["AGEP > 17"]).to_json()
    mutate(doc)
    with pytest.raises(QueryFileError):
        Filter.from_json(doc)


@pytest.mark.parametrize("text", ['{"kind": "filter", "kind": "filter"}', "[]", "nope", '{"x": NaN}'])
def test_filter_from_json_rejects_malformed_text(text):
    with pytest.raises(QueryFileError):
        Filter.from_json(text)
    with pytest.raises(QueryFileError):
        Condition.from_json(text)


def test_conversion_errors_use_the_where_field():
    for text, row in (("A > 1", {"A": "x"}), ("A > 1", {})):
        with pytest.raises(ConversionError) as info:
            parse_condition(text).evaluate(row)
        assert info.value.issues[0].field == "where"
