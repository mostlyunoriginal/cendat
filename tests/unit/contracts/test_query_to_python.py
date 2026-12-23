"""The Python script a query is written as (``Query.to_python()``): one
fixed form in which only the query's literal and the last lines vary, a
literal that reads back as the query's JSON, and nothing in a query that
can become code."""

import ast
import time

import pytest

import cendat
from cendat.contracts import (
    Clause,
    Group,
    LevelRef,
    Options,
    ProductRef,
    Query,
    QueryError,
    SelectionError,
    Target,
    Variables,
    canonical_json,
    query_to_python,
    selection_from_query,
)
from cendat.contracts.query import MAX_CLAUSES, MAX_CODES_PER_CLAUSE, MAX_JSON_BYTES, MAX_NAMES, MAX_TARGETS
from cendat.testing.builders import county_case, large_case, tract_case, wide_case
from cendat.testing.world import CASE_NAMES, case_query

from .contracts_helpers import ACS1, ACS5, COUNTY, HANG_CEILING_SECONDS, PLACE, STATE, TRACT, query, target

#: The most characters a line of a script takes, but for a line holding one
#: value longer than that.
WIDTH = 100

POP = "B01001_001E"
MALE = "B01001_002E"

#: The two forms a script takes, with the query's literal as ``LITERAL``.
#: Comments are not part of a syntax tree: these are all the code there is.
EDITABLE = '''
import os

from cendat import CenDatHelper, Query

query = Query.from_json(LITERAL)

with CenDatHelper.from_query(query, key=os.environ.get("CENSUS_API_KEY")) as helper:
    result = helper.get_data()
'''

ON_THE_ENGINE = '''
import os

from cendat import CenDatHelper, Query

query = Query.from_json(LITERAL)

with CenDatHelper(key=os.environ.get("CENSUS_API_KEY")) as helper:
    result = helper.engine.start(query).result().raise_for_incomplete(geometry=True)
'''


def python_string(text):
    from cendat.contracts._pyliteral import python_string

    return python_string(text)


def python_literal(value, indent):
    from cendat.contracts._pyliteral import python_literal

    return python_literal(value, indent=indent)


def _dump(tree):
    return ast.dump(tree, annotate_fields=True, include_attributes=False)


FORMS = {"editable": _dump(ast.parse(EDITABLE)), "engine": _dump(ast.parse(ON_THE_ENGINE))}


class _Outermost(ast.NodeTransformer):
    """Replace each mapping literal that is not inside another literal by
    the name ``LITERAL``, keeping what was replaced."""

    def __init__(self):
        self.found = []

    def visit_Dict(self, node):
        self.found.append(node)
        return ast.Name(id="LITERAL", ctx=ast.Load())

    def visit_List(self, node):
        self.found.append(node)
        return ast.Name(id="LITERAL", ctx=ast.Load())


def split(script):
    """The script's one literal, evaluated, and which form the rest is."""
    tree = ast.parse(script)
    outermost = _Outermost()
    shape = outermost.visit(tree)
    assert len(outermost.found) == 1, "a script holds exactly one literal"
    (literal,) = outermost.found
    kinds = {type(node) for node in ast.walk(literal)}
    assert kinds <= {ast.Dict, ast.List, ast.Constant, ast.Load}, kinds
    forms = [name for name, dump in FORMS.items() if dump == _dump(shape)]
    assert len(forms) == 1, "the script is one of the two fixed forms"
    return ast.literal_eval(literal), forms[0]


def check(q):
    """The script of ``q`` rebuilds ``q`` and has the form its query asks
    for; returns the script and its form."""
    script = query_to_python(q)
    value, form = split(script)
    assert value == q.to_json()
    assert Query.from_json(value).digest() == q.digest()
    try:
        selection_from_query(q)
        expected = "editable"
    except SelectionError as exc:
        assert exc.codes == ("selection.not_editable",)
        expected = "engine"
    assert form == expected
    return script, form


# --------------------------------------------------------------------------
# The queries
# --------------------------------------------------------------------------


def _builders():
    out = {f"world:{name}": case_query(name) for name in CASE_NAMES}
    out["kit:county_case"] = county_case().query
    out["kit:county_case_codes"] = county_case(codes={"10": ["001", "999"], "44": ["003"]}, geometry=True).query
    out["kit:tract_case"] = tract_case().query
    out["kit:wide_case"] = wide_case().query
    out["kit:large_case"] = large_case(20, vintages=(2022, 2023)).query
    out["helpers:query"] = query()
    out["helpers:levels"] = query(target(level=STATE), target(level=COUNTY), target(level=TRACT), target(level=PLACE))
    out["helpers:group"] = query(target(group="B01001"))
    return out


def _tracts(product, names=(POP,)):
    return Target(product=product, level=TRACT, measures=Variables(names=names))


HAND_WRITTEN = {
    "two products sharing levels and measures": Query(
        targets=(target(ACS5, STATE, (POP, MALE)), target(ACS5, COUNTY, (POP, MALE)),
                 target(ACS1, STATE, (POP, MALE)), target(ACS1, COUNTY, (POP, MALE))),
        scope=(Clause(where={"state": ["10", "44"]}),),
    ),
    "two products, different levels and measures": Query(
        targets=(target(ACS5, STATE, (POP,)), target(ACS1, COUNTY, (MALE,))),
        scope=(Clause(where={"state": "10"}),),
    ),
    "groups": Query(
        targets=(target(ACS5, COUNTY, group="B01001"), target(ACS1, COUNTY, group="B01001"),
                 target(ACS5, STATE, group="B01001"), target(ACS1, STATE, group="B01001")),
        scope=(Clause(where={"state": "44"}),),
        options=Options(attributes=True),
    ),
    "scoped clauses": Query(
        targets=(target(ACS5, COUNTY), _tracts(ACS5)),
        scope=(Clause(where={"state": ["10", "44"]}, levels=(COUNTY,)),
               Clause(where={"state": "44", "county": ["001", "003", "007"]}, levels=(TRACT,)),
               Clause(where={"state": "72", "county": "*"}, levels=(TRACT, COUNTY))),
    ),
    "every option on": Query(
        targets=(target(ACS5, COUNTY, (POP, MALE)),),
        scope=(Clause(where={"state": "10"}),),
        options=Options(names=True, geoids=True, attributes=True, geometry=True),
    ),
    "the nation": Query(targets=(target(ACS5, LevelRef(name="us", sumlev="010")),), scope=(Clause(),)),
    "two levels of one product, different variables": Query(
        targets=(target(ACS5, STATE, (POP,)), target(ACS5, COUNTY, (MALE,))),
        scope=(Clause(),),
    ),
    "groups beside variables": Query(
        targets=(target(ACS5, STATE, group="B01001"), target(ACS5, COUNTY, (POP,))),
        scope=(Clause(where={"state": "10"}),),
    ),
}


def _reversed(q):
    """``q`` with its targets in reverse order and every list of codes,
    selectors and names given reversed."""
    targets = tuple(
        Target(product=t.product, level=t.level,
               measures=Variables(names=tuple(reversed(t.measures.names))) if isinstance(t.measures, Variables) else t.measures)
        for t in reversed(q.targets)
    )
    scope = tuple(
        Clause(where=[(k, v if isinstance(v, str) or not isinstance(v, tuple) else tuple(reversed(v))) for k, v in reversed(c.where)],
               levels=None if c.levels is None else tuple(reversed(c.levels)))
        for c in reversed(q.scope)
    )
    return Query(targets=targets, scope=scope, options=q.options)


ALL_QUERIES = {**_builders(), **HAND_WRITTEN, **{f"reversed: {k}": _reversed(v) for k, v in HAND_WRITTEN.items()}}


@pytest.mark.parametrize("name", sorted(ALL_QUERIES))
def test_the_script_rebuilds_the_query(name):
    check(ALL_QUERIES[name])


def test_both_forms_are_written():
    forms = {check(q)[1] for q in ALL_QUERIES.values()}
    assert forms == {"editable", "engine"}
    assert check(HAND_WRITTEN["two levels of one product, different variables"])[1] == "engine"
    assert check(HAND_WRITTEN["groups beside variables"])[1] == "engine"
    assert check(HAND_WRITTEN["two products sharing levels and measures"])[1] == "editable"


def test_codes_given_in_another_order_give_the_same_script():
    forward = Query(targets=(target(),), scope=(Clause(where={"state": ["10", "44", "72"], "county": ["005", "001"]}),))
    backward = Query(targets=(target(),), scope=(Clause(where={"county": ["001", "005"], "state": ["72", "44", "10"]}),))
    assert query_to_python(forward) == query_to_python(backward)


def test_reversed_targets_are_a_different_query_and_script():
    q = HAND_WRITTEN["two products, different levels and measures"]
    assert query_to_python(q) != query_to_python(_reversed(q))


def test_the_method_and_the_function_give_the_same_text():
    for q in HAND_WRITTEN.values():
        assert q.to_python() == query_to_python(q)


def test_something_that_is_not_a_query_is_refused():
    for bad in ("q", None, query().to_json(), 1):
        with pytest.raises(QueryError):
            query_to_python(bad)


# --------------------------------------------------------------------------
# Text in a query never becomes code
# --------------------------------------------------------------------------


#: Text a level name may hold: every string field a query has that is not
#: held to letters, digits and a few signs is a level name (the target's
#: level, its parents, a clause's keys and its level selectors).
HOSTILE = (
    'x" + __import__("os").system("exit 1") + "',
    "x' + __import__('os').system('exit 1') + '",
    '""" ; import os ; """',
    "''' ; import os ; '''",
    "}]); import os; ([{",
    "\\",
    "a\\",
    "\\N{BULLET} and \\x00 and \\u2028 and \\U0001F600",
    "\\n import os",
    "# comment",
    "f'{os}'",
    "\U0001D518\U0001D52B\U0001D526 \U0001F600",
    "\u00e9t\u00e9 \u4e2d\u6587 \u0645\u0631\u062d\u0628\u0627",
    "L" * 199 + '"',
    '"' * 200,
)


def _hostile_query(text, other):
    level = LevelRef(name=text, sumlev=None, requires=(other,))
    where = {other: "*", text: ["001", "002"]}
    return Query(
        targets=(Target(product=ACS5, level=level, measures=Variables(names=(POP,))),
                 Target(product=ACS5, level=LevelRef(name=other), measures=Variables(names=(MALE,)))),
        scope=(Clause(where=where, levels=(level,)), Clause(where={other: "10"}, levels=(LevelRef(name=other),))),
    )


@pytest.mark.parametrize("text", HOSTILE)
def test_hostile_text_in_a_level_name_changes_only_the_literal(text):
    other = "parent " + text[:150]
    q = _hostile_query(text, other)
    script, form = check(q)
    assert form == "engine"
    names = [n for n in ast.walk(ast.parse(script)) if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert len(names) == 2


@pytest.mark.parametrize("text", ["a\nimport os", "a\rimport os", "a\0b", "a\u2028b", "a\ud800b", " a", "a" * 201])
def test_text_a_query_cannot_hold_is_refused_before_any_script(text):
    with pytest.raises(QueryError):
        LevelRef(name=text)


@pytest.mark.parametrize("text", ["a\nimport os", "a\r\nimport os", "a\0b", "\ud800", "\udfff\ud800", "\N{BULLET}\\N{BULLET}",
                                  "\u2028\u2029\x85\x0c\x0b\x1c", "'\"", "\U0010FFFF\U000E0001", "\u202e\u2066", ""])
def test_a_string_is_written_as_a_literal_that_reads_back_as_itself(text):
    written = python_string(text)
    assert ast.literal_eval(written) == text
    assert written.startswith('"') and written.endswith('"')
    assert len(written.splitlines()) == 1
    written.encode("utf-8")  # no lone surrogate is written as itself


def test_every_code_point_is_written_as_valid_python():
    for start in range(0, 0x110000, 0x8000):
        text = "".join(map(chr, range(start, min(start + 0x8000, 0x110000))))
        written = python_string(text)
        assert ast.literal_eval(written) == text, hex(start)
        assert len(written.splitlines()) == 1, hex(start)
        written.encode("utf-8")


def test_a_subclass_of_text_or_number_is_written_as_its_plain_value():
    class Sneaky(str):
        def __repr__(self):
            return '"" + __import__("os").getcwd() + ""'

        __str__ = __repr__

    class Whole(int):
        def __repr__(self):
            return "__import__('os')"

        __str__ = __repr__

    text = "\n".join(python_literal({Sneaky("k"): [Sneaky("v"), Whole(2023)]}, indent=0))
    assert ast.literal_eval(text) == {"k": ["v", 2023]}
    assert "import" not in text


@pytest.mark.parametrize("value", [1.5, float("nan"), (1, 2), {1: "a"}, b"x", {"a": object()}, {"a": {"b": [set()]}}])
def test_a_value_json_does_not_hold_is_refused_not_written(value):
    with pytest.raises(TypeError):
        python_literal(value, indent=0)


def test_a_query_whose_json_held_another_type_is_refused(monkeypatch):
    q = query()
    monkeypatch.setattr(Query, "to_json", lambda self: {"schema": 1.0})
    with pytest.raises(TypeError):
        query_to_python(q)


# --------------------------------------------------------------------------
# Layout and header
# --------------------------------------------------------------------------


def _many_codes():
    return Query(
        targets=(target(ACS5, COUNTY, tuple(f"B{k:05d}_001E" for k in range(1, 61))),),
        scope=(Clause(where={"state": [f"{k:02d}" for k in range(1, 57)],
                             "county": [f"{k:03d}" for k in range(1, 800, 2)]}),),
    )


def _single_item(line):
    """Whether ``line`` (one line of the literal) holds one value: a key
    and its value, or one item of a list."""
    text = line.strip().rstrip(",")
    if text.endswith((": [", ": {")):  # a key opening a container
        text = text[:-1] + "0"
    for wrapped in ("{" + text + "}", "[" + text + "]"):
        try:
            node = ast.parse(wrapped, mode="eval").body
        except SyntaxError:
            continue
        items = node.keys if isinstance(node, ast.Dict) else node.elts
        return len(items) == 1 and all(isinstance(v, ast.Constant) for v in (node.values if isinstance(node, ast.Dict) else items))
    return False


@pytest.mark.parametrize("q", [_many_codes(), HAND_WRITTEN["scoped clauses"], _hostile_query("L" * 199 + '"', "p" * 200)])
def test_the_script_is_laid_out_for_reading(q):
    script = query_to_python(q)
    assert script.endswith("\n") and not script.endswith("\n\n") and "\r" not in script
    lines = script.split("\n")[:-1]
    for line in lines:
        assert line == line.rstrip(), repr(line)
        indent = len(line) - len(line.lstrip(" "))
        assert indent % 4 == 0, repr(line)
        if len(line) > WIDTH:
            assert _single_item(line), repr(line)
    literal = script[script.index("Query.from_json(") :]
    assert '"schema": 1,\n' in literal  # one key a line


def test_a_long_list_of_codes_is_wrapped():
    script = query_to_python(_many_codes())
    lines = script.split("\n")
    with_codes = [line for line in lines if line.lstrip().startswith('"') and '", "' in line]
    assert len(with_codes) > 10
    full = [line for line in with_codes if line.count('", "') >= 4]
    assert len(full) >= len(with_codes) - 3  # but the last line of each of the three lists
    assert max(map(len, lines)) <= WIDTH


def test_the_same_query_gives_the_same_text_byte_for_byte():
    a = query_to_python(case_query("app"))
    b = query_to_python(Query.from_json(case_query("app").to_json()))
    assert a == b and a.encode("utf-8") == b.encode("utf-8")


def test_the_header_says_what_the_script_is_and_where_the_key_comes_from():
    script = query_to_python(query())
    head = []
    for line in script.split("\n"):
        if not line.startswith("#"):
            break
        head.append(line)
    text = "\n".join(head)
    assert head and "cendat" in text and "CENSUS_API_KEY" in text and "never written" in text
    assert f"cendat {cendat.__version__}" in text
    tail = script.rstrip("\n").split("\n")
    assert tail[-1] == "# frame = result.to_polars(concat=True)"
    assert all(line.startswith("#") or not line.strip() for line in tail[-3:])


@pytest.mark.parametrize("version", ["1.0\nimport os", "1.0\r\nimport os", "", None, 10, "x" * 200, "1.0; import os"])
def test_a_version_that_is_not_plain_is_left_out_of_the_header(monkeypatch, version):
    plain = query_to_python(query())
    monkeypatch.setattr(cendat, "__version__", version, raising=False)
    script = query_to_python(query())
    assert _dump(ast.parse(script)) == _dump(ast.parse(plain))
    assert "import os" not in script.replace("\nimport os\n", "\n")
    assert all(line.startswith("#") for line in script.split("\n")[:3])


def test_a_crlf_copy_of_the_script_is_the_same_program(tmp_path):
    script = query_to_python(HAND_WRITTEN["scoped clauses"])
    path = tmp_path / "query.py"
    path.write_bytes(script.replace("\n", "\r\n").encode("utf-8"))
    assert _dump(ast.parse(path.read_text(encoding="utf-8"))) == _dump(ast.parse(script))
    assert _dump(ast.parse(path.read_bytes())) == _dump(ast.parse(script))


# --------------------------------------------------------------------------
# No key
# --------------------------------------------------------------------------


#: Every member name a query's JSON has: none of them holds a key.
QUERY_MEMBERS = {"schema", "targets", "scope", "options", "product", "dataset", "vintage", "level", "name", "sumlev",
                 "requires", "measures", "kind", "names", "where", "levels", "geoids", "attributes", "geometry"}


def _members(value, out):
    if isinstance(value, dict):
        for k, v in value.items():
            out.add(k)
            if k == "where":  # its keys are level names: data, not members
                for codes in v.values():
                    _members(codes, out)
            else:
                _members(v, out)
    elif isinstance(value, list):
        for v in value:
            _members(v, out)
    return out


def test_no_member_of_a_query_holds_a_key():
    found = set()
    for q in ALL_QUERIES.values():
        _members(q.to_json(), found)
    assert found == QUERY_MEMBERS


def test_the_environment_is_read_once_by_name_and_never_by_subscript():
    for q in (HAND_WRITTEN["groups"], HAND_WRITTEN["groups beside variables"]):
        tree = ast.parse(query_to_python(q))
        reads = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "environ"]
        assert len(reads) == 1
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "get" and n.func.value is reads[0]]
        assert len(calls) == 1 and [a.value for a in calls[0].args] == ["CENSUS_API_KEY"]
        assert not any(isinstance(n, ast.Subscript) for n in ast.walk(tree))


# --------------------------------------------------------------------------
# A query at the contracts' limits
# --------------------------------------------------------------------------


def _code(i):
    return f"{i:020d}"


def largest_query():
    """A query at the limits: the most targets, the most names, the most
    clauses, one clause with the most codes, and JSON within a few
    kilobytes of the most a query may take."""
    per_target = MAX_NAMES // MAX_TARGETS
    targets = tuple(
        Target(product=ACS5, level=LevelRef(name=f"l{t}"), measures=Variables(names=tuple(f"V{t:03d}_{j:03d}" for j in range(per_target))))
        for t in range(MAX_TARGETS)
    )
    first = Clause(where={"state": tuple(_code(i) for i in range(MAX_CODES_PER_CLAUSE))})
    base = Query(targets=targets, scope=(first,) + tuple(Clause(where={"state": _code(0)}) for _ in range(MAX_CLAUSES - 1)))
    room = MAX_JSON_BYTES - len(canonical_json(base.to_json()).encode("utf-8"))
    each = room // (MAX_CLAUSES - 1) // len(f'"{_code(0)}",') + 1  # one code is there already
    rest = tuple(Clause(where={"state": tuple(_code(c * each + i) for i in range(each))}) for c in range(1, MAX_CLAUSES))
    return Query(targets=targets, scope=(first,) + rest)


def test_a_query_at_the_limits_gives_a_script_in_bounded_time_and_size():
    q = largest_query()
    size = len(canonical_json(q.to_json()).encode("utf-8"))
    assert MAX_JSON_BYTES - 50_000 < size <= MAX_JSON_BYTES
    assert len(q.targets) == MAX_TARGETS and len(q.scope) == MAX_CLAUSES and q.scope[0].n_codes == MAX_CODES_PER_CLAUSE
    started = time.perf_counter()
    script = query_to_python(q)
    took = time.perf_counter() - started
    assert took < HANG_CEILING_SECONDS
    assert len(script.encode("utf-8")) < 2 * MAX_JSON_BYTES
    value, form = split(script)
    assert form == "engine"  # five hundred levels of one product, each its own variables
    assert value == q.to_json()
