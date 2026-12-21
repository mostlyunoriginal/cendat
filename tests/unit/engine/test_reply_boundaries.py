"""What a reply must be before it can settle anything: a header with no rows
is checked like any table, only HTTP 204 is empty without a header, a lookup
is checked against everything its request asked for, no reply check ever
raises, and a boundary is a closed polygon with one shape per identifier."""

import json
import math
import os
import random

import pytest

from cendat.contracts import ALL, CendatError, Feature, ProductRef, Reply, ReplyTable, Request, RunSettings, RunState
from cendat.contracts import result as R
from cendat.contracts.transport import SendFacts, classify
from cendat.engine import Credential
from cendat.engine import checks as C
from cendat.testing import (
    TEST_KEY,
    Empty,
    EmptyTable,
    Fatal,
    Features,
    Gate,
    ReferenceEngine,
    Rows,
    Scenario,
    Stall,
    county_case,
    tract_case,
)

ACS = ProductRef(dataset="acs/acs5", vintage=2023)
SQUARE = '{"type":"Polygon","coordinates":[[[0,0],[2,0],[2,1],[0,1],[0,0]]]}'
OTHER = '{"type":"Polygon","coordinates":[[[5,5],[6,5],[6,6],[5,6],[5,5]]]}'
#: Seeds for the generated inputs: ``CENDAT_CHECKS_SEED`` sets the first,
#: ``CENDAT_CHECKS_CASES`` how many values each check is fed.
SEED = int(os.environ.get("CENDAT_CHECKS_SEED", "20261219"))
CASES = int(os.environ.get("CENDAT_CHECKS_CASES", "3000"))


@pytest.fixture
def make(key):
    engines = []

    def build(*cases, **kw):
        e = ReferenceEngine(Scenario(*cases), kw.pop("credential", key), **kw)
        engines.append(e)
        return e

    yield build
    for e in engines:
        e.close()


def lookup_request(level="county", path=(("state", "44"),)):
    return Request(endpoint="data", product=ACS, get=("NAME",), for_=(level, ALL),
                   in_=tuple((n, ALL if c is ALL else (c,)) for n, c in path))


def rows_of(result):
    return sum(s.n_rows for s in result.sets)


def work_of(result, kind):
    return [w for w in result.coverage.work if w.work.kind == kind]


# --------------------------------------------------------------------------
# A header with no rows is a table; only HTTP 204 is empty
# --------------------------------------------------------------------------


def test_a_header_only_lookup_reply_never_settles_a_target_as_empty(make):
    """A failed lookup, a retry cancelled during the lookup, then a retry
    whose lookup reply is a header that lacks NAME and the parent: nothing
    may settle. The whole answer is nine tracts."""
    gate = Gate()
    case = tract_case()
    case.on("lookup", Fatal(), Stall(gate), Rows(("county",), ()))
    e = make(case)
    settings = RunSettings(retries=0)
    first = e.start(case.query, settings=settings).result(timeout=30)
    assert not first.complete and rows_of(first) == 0
    second_run = e.retry(first, settings=settings)
    assert gate.wait_entered(10)
    second_run.cancel()
    second = second_run.result(timeout=30)
    gate.release()
    assert second_run.state == RunState.CANCELLED and rows_of(second) == 0
    third_run = e.retry(second, settings=settings)
    third = third_run.result(timeout=30)
    assert third_run.state != RunState.COMPLETED and not third.complete and rows_of(third) == 0
    (last,) = [w for w in work_of(third, "lookup") if w.run == third.run_id]
    assert last.state == "failed" and last.failure.cause == "malformed_reply"
    assert last.attempts[-1].status == 200
    fourth = e.retry(third, settings=settings).result(timeout=30)
    assert fourth.complete and rows_of(fourth) == 9


@pytest.mark.parametrize(
    "outcome, status, rows",
    [(Empty(), 204, 0), (EmptyTable(), 200, 0), (Rows(("NAME", "state", "county"), ()), 200, 0)],
    ids=["no-content", "empty-table", "rows-with-the-right-header"],
)
def test_a_lookup_is_empty_only_after_its_header_is_checked_and_says_which_it_was(make, outcome, status, rows):
    case = tract_case()
    case.on("lookup", outcome)
    result = make(case).start(case.query).result(timeout=30)
    (lookup,) = work_of(result, "lookup")
    assert lookup.state == "empty" and lookup.attempts[-1].status == status
    assert result.complete and rows_of(result) == rows


@pytest.mark.parametrize("header", [("county",), ("NAME", "county"), ("state", "county"), ("NAME", "state", "county", "tract")])
def test_a_lookup_reply_without_a_column_it_asked_for_is_malformed_with_or_without_rows(make, header):
    for rows in ((), (tuple("001" if h == "county" else "44" if h == "state" else "x" for h in header),)):
        case = tract_case()
        case.on("lookup", Rows(header, rows))
        result = make(case).start(case.query, settings=RunSettings(retries=0)).result(timeout=30)
        (lookup,) = work_of(result, "lookup")
        assert lookup.state == "failed" and lookup.failure.cause == "malformed_reply", (header, rows)
        assert not result.complete


@pytest.mark.parametrize(
    "outcome, status, state, kind",
    [
        (Empty(), 204, "empty", None),
        (EmptyTable(), 200, "empty", None),
        (Rows(("NAME", "state", "county"), ()), 200, "failed", "schema_mismatch"),
        (Rows(("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county", "EXTRA"), ()), 200, "failed", "schema_mismatch"),
    ],
    ids=["no-content", "empty-table", "header-lacks-columns", "header-has-extra"],
)
def test_a_data_reply_with_a_header_and_no_rows_is_checked_before_it_settles(make, outcome, status, state, kind):
    case = county_case({"10": ["001", "003"]})
    case.on("data", outcome)
    result = make(case).start(case.query, settings=RunSettings(retries=0)).result(timeout=30)
    (data,) = work_of(result, "data")
    assert data.state == state and data.attempts[-1].status == status
    assert (data.failure.kind if data.failure else None) == kind
    assert result.complete == (state == "empty")


def test_the_transport_never_turns_a_header_into_an_empty_reply():
    assert classify(SendFacts(status=200, body="table")).outcome == "table"
    assert classify(SendFacts(status=204)).outcome == "empty"
    with pytest.raises(ValueError):
        SendFacts(status=200, body="empty_table")
    bare = Reply(outcome="table", status=200, table=ReplyTable(header=("NAME", "state"), rows=()))
    assert bare.rows_empty and bare.table.header == ("NAME", "state")
    assert Reply(outcome="empty", status=204).rows_empty
    assert not Reply(outcome="table", status=200, table=ReplyTable(header=("a",), rows=(("1",),))).rows_empty
    for bad in ({"outcome": "empty", "status": 200}, {"outcome": "empty"},
                {"outcome": "table", "status": 204, "table": ReplyTable(header=("a",), rows=())}):
        with pytest.raises(ValueError):
            Reply(**bad)


# --------------------------------------------------------------------------
# A lookup is checked against its request
# --------------------------------------------------------------------------


def test_a_code_may_repeat_under_different_parents_never_under_the_same_ones():
    wildcard = lookup_request("county", (("state", ALL),))
    header = ("NAME", "state", "county")
    assert C.check_lookup(header, [("a", "10", "001"), ("b", "44", "001"), ("c", "44", "003")], wildcard) == ("001", "003")
    same = C.check_lookup(header, [("a", "44", "001"), ("b", "44", "001")], wildcard)
    assert same.kind == "malformed_reply" and "same parents" in same.reason
    explicit = lookup_request("county", (("state", "44"),))
    assert C.check_lookup(header, [("a", "44", "001"), ("b", "44", "001")], explicit).kind == "malformed_reply"
    tracts = lookup_request("tract", (("state", "44"), ("county", ALL)))
    rows = [("a", "44", "001", "000100"), ("b", "44", "003", "000100")]
    assert C.check_lookup(("NAME", "state", "county", "tract"), rows, tracts) == ("000100",)
    assert C.check_lookup(("NAME", "state", "county", "tract"), rows + [("c", "44", "003", "000100")], tracts).kind == "malformed_reply"


def test_a_lookup_needs_every_column_its_request_names():
    request = lookup_request("tract", (("state", "44"), ("county", "001")))
    assert C.lookup_columns(request) == ("NAME", "state", "county", "tract")
    good = ("NAME", "state", "county", "tract")
    assert C.check_lookup(good, [("a", "44", "001", "000200"), ("b", "44", "001", "000100")], request) == ("000100", "000200")
    assert C.check_lookup(good, [], request) == ()
    for header in (("tract",), ("NAME", "tract"), ("NAME", "state", "tract"), ("state", "county", "tract")):
        assert C.check_lookup(header, [], request).kind == "malformed_reply", header
    wrong_parent = C.check_lookup(good, [("a", "44", "003", "000100")], request)
    assert wrong_parent.kind == "malformed_reply" and "county" in wrong_parent.reason
    wildcard = lookup_request("county", (("state", ALL),))
    assert C.check_lookup(("NAME", "state", "county"), [("a", "10", "001"), ("b", "44", "003")], wildcard) == ("001", "003")
    assert C.check_lookup(("NAME", "state", "county"), [("a", "", "001")], wildcard).kind == "malformed_reply"
    with pytest.raises(TypeError):
        C.check_lookup(good, [], "county")


# --------------------------------------------------------------------------
# No reply check raises
# --------------------------------------------------------------------------


def _random_json(rng, depth=0):
    choice = rng.randrange(12 if depth < 5 else 7)
    if choice == 0:
        return None
    if choice == 1:
        return rng.choice([True, False])
    if choice == 2:
        return rng.choice([0, -1, 1, 2 ** 64, -(10 ** 400), 10 ** 400, rng.randrange(-1000, 1000)])
    if choice == 3:
        return rng.choice([0.5, -0.0, 1e308, float("nan"), float("inf"), -float("inf"), rng.random()])
    if choice in (4, 5, 6):
        return rng.choice(["", "001", "44", "NAME", "county", "state", "tract", "Polygon", "MultiPolygon", "Point",
                           "GeometryCollection", "coordinates", "type", "null", "[", "{}", "\x00", "\ud800", "é" * 3])
    if choice in (7, 8, 9):
        return [_random_json(rng, depth + 1) for _ in range(rng.randrange(6))]
    return {rng.choice(["type", "coordinates", "geometries", "NAME", "x"]): _random_json(rng, depth + 1)
            for _ in range(rng.randrange(4))}


def _geometry_text(rng):
    """Mostly geometry-shaped JSON text, often a little wrong."""
    kind = rng.choice(["Polygon", "MultiPolygon", "Point", "LineString", "GeometryCollection", ["Polygon"], {"a": 1}, None, 7])
    ring = [[rng.choice([0, 1, 2, 10 ** 400, 2 ** 70, -1.5, None, "1", True, [0]]) for _ in range(rng.randrange(4))]
            for _ in range(rng.randrange(7))]
    if ring and rng.random() < 0.5:
        ring.append(ring[0])
    coordinates = rng.choice([ring, [ring], [[ring]], [[]], [], [[[0, 0]]], _random_json(rng)])
    obj = rng.choice([{"type": kind, "coordinates": coordinates}, {"type": kind}, _random_json(rng)])
    text = json.dumps(obj, allow_nan=True)
    return rng.choice([text, text[: rng.randrange(len(text) + 1)], "[" * 100_000, "NaN", text])


def _expectation(rng):
    header = rng.choice([("B01001_001E", "NAME", "GEO_ID", "state", "county"), ("NAME", "county")])
    return C.ReplyExpectation(columns=header, level="county", parents=("state",),
                              asked=(("state", ("10",)), ("county", rng.choice([ALL, ("001",)]))),
                              sumlev=rng.choice([None, "050"]),
                              layout=rng.choice([None, C.IdentifierLayout("0500000US", ("state", "county"))]))


def test_no_reply_check_raises_for_any_json_value():
    rng = random.Random(SEED)
    request = lookup_request()
    for i in range(CASES):
        header = rng.choice([_random_json(rng), ["NAME", "state", "county"], ["county"], ("B01001_001E", "NAME", "GEO_ID", "state", "county")])
        rows = rng.choice([_random_json(rng), [[_random_json(rng) for _ in range(3)] for _ in range(rng.randrange(3))],
                           [["a", "44", "001"]], [["5", "x", "0500000US10001", "10", "001"]]])
        where = f"seed {SEED} case {i}"
        out = C.check_table(header, rows, _expectation(rng))
        assert isinstance(out, (C.Checked, C.ReplyProblem)), where
        out = C.check_lookup(header, rows, request)
        assert isinstance(out, (tuple, C.ReplyProblem)), where
        text = _geometry_text(rng) if rng.random() < 0.8 else _random_json(rng)
        made = C.feature_from_geojson(rng.choice(["g", "", None, 5, ["g"]]), text)
        assert isinstance(made, (str, C.Feature)), where
        problem = R.geojson_problem(text)
        assert problem is None or isinstance(problem, str), where
        try:
            Feature(geoid="g", geojson=text, bounds=(0, 0, 1, 1))
        except ValueError:
            pass
        else:
            assert problem is None, where
        items = rng.choice([[("g", text), ("g", SQUARE)], [(_random_json(rng), text)], _random_json(rng), [text], [[1, 2, 3]]])
        features, refused = C.check_features(items)
        assert isinstance(features, dict) and isinstance(refused, dict), where
        features, refused = C.reconcile_features({"g": C.feature_from_geojson("g", SQUARE)}, {"h": "x"}, items)
        assert isinstance(features, dict) and isinstance(refused, dict), where


@pytest.mark.parametrize(
    "text",
    [
        '{"type":["Polygon"],"coordinates":[[[0,0],[1,0],[1,1],[0,0]]]}',
        '{"type":{"a":1},"coordinates":[[[0,0],[1,0],[1,1],[0,0]]]}',
        '{"type":"Point","coordinates":[1%s,0]}' % ("0" * 400),
        '{"type":"Polygon","coordinates":[[[0,0],[1%s,0],[1,1],[0,0]]]}' % ("0" * 400),
        '{"type":"Polygon","coordinates":[[[0,0],[1e400,0],[1,1],[0,0]]]}',
        '{"type":"Polygon","coordinates":[[[0,0],[NaN,0],[1,1],[0,0]]]}',
        '{"type":"Polygon","coordinates":[[[0,0],[1%s,0],[1,1],[0,0]]]}' % ("0" * 5000),
        "[" * 100_000,
    ],
    ids=["type-array", "type-object", "huge-int-point", "huge-int-ring", "overflowing-float", "nan", "too-many-digits", "deep"],
)
def test_a_geometry_that_once_raised_gives_no_boundary(text):
    made = C.feature_from_geojson("g", text)
    assert isinstance(made, str)
    assert isinstance(R.geojson_problem(text), str)
    with pytest.raises(ValueError):
        Feature(geoid="g", geojson=text, bounds=(0, 0, 1, 1))
    features, refused = C.check_features([("g", text)])
    assert features == {} and "g" in refused


@pytest.mark.parametrize(
    "geometry",
    [
        {"type": "Polygon", "coordinates": [[]]},
        {"type": "Polygon", "coordinates": [[[0, 0]]]},
        {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [0, 0]]]},
        {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1]]]},
        {"type": "Polygon", "coordinates": []},
        {"type": "MultiPolygon", "coordinates": []},
        {"type": "MultiPolygon", "coordinates": [[]]},
        {"type": "MultiPolygon", "coordinates": [[[[0, 0], [1, 0], [1, 1], [0, 0]]], [[[0, 0]]]]},
        {"type": "Point", "coordinates": [0, 0]},
        {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
        {"type": "GeometryCollection", "geometries": [json.loads(SQUARE)]},
        {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [True, 0]]]},
    ],
    ids=["empty-ring", "one-position", "three-positions", "open-ring", "no-rings", "no-polygons", "empty-polygon",
         "one-bad-polygon", "point", "line", "collection", "boolean"],
)
def test_only_a_closed_polygon_is_a_boundary(geometry):
    assert isinstance(C.feature_from_geojson("g", json.dumps(geometry)), str)


def test_polygons_and_multipolygons_are_boundaries_with_their_bounds():
    assert C.feature_from_geojson("g", SQUARE).bounds == (0.0, 0.0, 2.0, 1.0)
    multi = {"type": "MultiPolygon", "coordinates": [json.loads(SQUARE)["coordinates"], json.loads(OTHER)["coordinates"]]}
    assert C.feature_from_geojson("g", json.dumps(multi)).bounds == (0.0, 0.0, 6.0, 6.0)
    holed = {"type": "Polygon", "coordinates": [[[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]], [[1, 1], [2, 1], [2, 2], [1, 1]]]}
    assert C.feature_from_geojson("g", json.dumps(holed)).bounds == (0.0, 0.0, 4.0, 4.0)
    third = {"type": "Polygon", "coordinates": [[[0, 0, 7], [1, 0, 7], [1, 1, 7], [0, 0, 7]]]}
    assert all(math.isfinite(v) for v in C.feature_from_geojson("g", json.dumps(third)).bounds)


# --------------------------------------------------------------------------
# One shape per identifier, across replies too
# --------------------------------------------------------------------------


def test_reconciling_applies_the_conflict_rule_across_replies():
    first, refused = C.check_features([("a", SQUARE), ("b", SQUARE)])
    again, refused = C.reconcile_features(first, refused, [("a", SQUARE), ("b", OTHER), ("c", OTHER)])
    assert set(again) == {"a", "c"} and "two different shapes" in refused["b"]
    assert set(first) == {"a", "b"}  # the arguments are not changed
    later, refused = C.reconcile_features(again, refused, [("b", SQUARE)])
    assert "b" not in later and "b" in refused  # refused once, refused for the run


def test_two_shapes_for_one_identifier_in_two_replies_give_its_row_no_boundary(make):
    case = county_case({"10": ["001"], "44": ["001"]}, geometry=True)
    first = case.features[0]["0500000US10001"]
    # The first boundary reply holds the true shape; the second, for the
    # other state, repeats the identifier with another shape.
    case.on("geometry", Features(((first.geoid, first.geojson),)), target=0, where={"state": "10"})
    case.on("geometry", Features(((first.geoid, OTHER), ("0500000US44001", case.features[0]["0500000US44001"].geojson))),
            target=0, where={"state": "44"})
    result = make(case).start(case.query).result(timeout=30)
    held = {f.geoid for f in result[0].geometry.features()}
    assert held == {"0500000US44001"}
    assert not result.complete and result.data_complete
    (notice,) = [n for n in result.notices if n.code == "geometry.conflicting_feature"]
    assert notice.value == "1" and "set 0" in notice.message


def test_a_case_with_a_conflicting_identifier_still_loses_that_boundary(make):
    case = county_case({"10": ["001", "003"]}, geometry=True)
    case.conflicting = frozenset({"0500000US10003"})
    result = make(case).start(case.query).result(timeout=30)
    assert {f.geoid for f in result[0].geometry.features()} == {"0500000US10001"}
    assert [n.value for n in result.notices if n.code == "geometry.conflicting_feature"] == ["1"]


def test_without_a_conflict_there_is_no_conflict_notice(make):
    case = county_case({"10": ["001", "003"]}, geometry=True)
    result = make(case).start(case.query).result(timeout=30)
    assert result.complete and not [n for n in result.notices if n.code == "geometry.conflicting_feature"]


def test_one_shape_rule_lives_in_the_contracts_and_the_checks_use_it():
    assert C.BOUNDARY_TYPES is R.BOUNDARY_TYPES and C.MIN_RING_POSITIONS is R.MIN_RING_POSITIONS
    for text in (SQUARE, OTHER, '{"type":"Point","coordinates":[0,0]}', '{"type":"Polygon","coordinates":[[]]}'):
        assert (R.geojson_problem(text) is None) == isinstance(C.feature_from_geojson("g", text), Feature)


def test_a_saved_feature_that_is_no_longer_a_boundary_is_refused_by_the_loader(make, tmp_path, monkeypatch):
    """A result saved while a point still counted as a boundary loads with
    the package's own error, not a bare exception."""
    from cendat.engine import load_result

    case = county_case({"10": ["001"]}, geometry=True)
    point = '{"type":"Point","coordinates":[0,0]}'
    with monkeypatch.context() as m:
        m.setattr(R, "geojson_problem", lambda text: None)
        m.setattr(C, "feature_from_geojson", lambda geoid, text: Feature(geoid=geoid, geojson=point, bounds=(0, 0, 0, 0)))
        result = make(case).start(case.query).result(timeout=30)
        assert result[0].geometry.n_features == 1
        result.save(tmp_path / "old")
        result.close()
    with pytest.raises(CendatError) as info:
        load_result(tmp_path / "old")
    assert info.value.codes == ("file.damaged",) and "not a usable boundary" in str(info.value)


def test_the_key_length_bounds_have_one_home():
    from cendat.contracts import PlanningInputs
    from cendat.contracts import transport as T
    from cendat.engine import credential as K

    assert (K.MIN_KEY_LENGTH, K.MAX_KEY_LENGTH) == (T.MIN_KEY_LENGTH, T.MAX_KEY_LENGTH) == (32, 128)
    for n in (0, 32, 40, 128):
        assert T.is_key_length(n) and PlanningInputs(key_length=n).key_length == n
    for n in (1, 16, 31, 129, True, 40.0):
        assert not T.is_key_length(n)
        with pytest.raises(ValueError):
            PlanningInputs(key_length=n)
    assert Credential("a" * 32).length == 32


def test_a_credential_like_an_identifier_cannot_be_made():
    from cendat.contracts import CredentialError

    with pytest.raises(CredentialError):
        Credential("1400000us44001000100")
    assert len(TEST_KEY) >= 32


# --------------------------------------------------------------------------
# A code in a reply is a code
# --------------------------------------------------------------------------

COUNTY_HEADER = ("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county")
NOT_CODES = ("   ", " ", "\t", " 001", "\n001", "0" * 21, "00\x001", "001\n", "-01", "é01", "0/1")


def _county_expectation(county=ALL, layout=True):
    return C.ReplyExpectation(columns=COUNTY_HEADER, level="county", parents=("state",),
                              asked=(("state", ("10",)), ("county", county)), sumlev="050",
                              layout=C.IdentifierLayout("0500000US", ("state", "county")) if layout else None)


@pytest.mark.parametrize("code", NOT_CODES)
def test_a_data_reply_whose_code_is_not_a_code_is_malformed_even_with_a_matching_identifier(code):
    good = ("1", "2", "C1", "0500000US10001", "10", "001")
    for layout in (True, False):
        out = C.check_table(COUNTY_HEADER, [good, ("4", "5", "X", "0500000US10" + code, "10", code)], _county_expectation(layout=layout))
        assert isinstance(out, C.ReplyProblem) and out.kind == "malformed_reply", (code, layout)
        parent = C.check_table(COUNTY_HEADER, [("4", "5", "X", "0500000US" + code + "001", code, "001")],
                               C.ReplyExpectation(columns=COUNTY_HEADER, level="county", parents=("state",)))
        assert isinstance(parent, C.ReplyProblem) and parent.kind == "malformed_reply", code
    assert isinstance(C.check_table(COUNTY_HEADER, [good, ("4", "5", "X", "0500000US10 01", "10", " 01".strip() + " ")],
                                    _county_expectation(layout=False)), C.Checked)  # a trailing space is in the grammar


@pytest.mark.parametrize("code", NOT_CODES)
def test_a_lookup_reply_whose_code_is_not_a_code_is_malformed(code):
    wildcard = lookup_request("county", (("state", ALL),))
    header = ("NAME", "state", "county")
    out = C.check_lookup(header, [("a", "10", "001"), ("b", "10", code)], wildcard)
    assert isinstance(out, C.ReplyProblem) and out.kind == "malformed_reply", code
    out = C.check_lookup(header, [("a", code, "001")], wildcard)
    assert isinstance(out, C.ReplyProblem) and out.kind == "malformed_reply", code


def test_a_lookup_with_explicit_codes_in_its_for_accepts_only_those_codes():
    states = Request(endpoint="data", product=ACS, get=("NAME",), for_=("state", ("10",)), in_=())
    out = C.check_lookup(("NAME", "state"), [("Rhode Island", "44")], states)
    assert isinstance(out, C.ReplyProblem) and out.kind == "malformed_reply" and "state" in out.reason
    assert C.check_lookup(("NAME", "state"), [("Delaware", "10")], states) == ("10",)
    assert C.check_lookup(("NAME", "state"), [], states) == ()
    counties = Request(endpoint="data", product=ACS, get=("NAME",), for_=("county", ("001", "003")), in_=(("state", ("44",)),))
    header = ("NAME", "state", "county")
    assert C.check_lookup(header, [("a", "44", "001"), ("b", "44", "003")], counties) == ("001", "003")
    assert C.check_lookup(header, [("a", "44", "001"), ("b", "44", "005")], counties).kind == "malformed_reply"


def test_a_wildcard_reply_whose_code_is_blank_never_completes_a_run(make):
    """The reply comes every time it is asked for (a malformed reply is sent again)."""
    case = county_case({"10": ["001", "003"]})
    blank = Rows(COUNTY_HEADER, (("1", "2", "C1", "0500000US10001", "10", "001"), ("2", "3", "C3", "0500000US10003", "10", "003"),
                                 ("4", "5", "X", "0500000US10   ", "10", "   ")))
    case.on("data", *[blank] * 8)
    result = make(case).start(case.query).result(timeout=30)
    assert not result.complete
    assert {f["kind"] for f in result.failures} == {"malformed_reply"}
