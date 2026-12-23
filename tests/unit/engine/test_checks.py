"""The reply checks every engine makes: tables, lookups and boundaries."""

import pytest

from cendat.contracts import ALL, ProductRef, Request
from cendat.engine.checks import (
    Checked,
    IdentifierLayout,
    ReplyExpectation,
    ReplyProblem,
    check_features,
    check_lookup,
    check_table,
    feature_from_geojson,
)

HEADER = ("B01001_001E", "NAME", "GEO_ID", "state", "county")
LAYOUT = IdentifierLayout("0500000US", ("state", "county"))
EXPECT = ReplyExpectation(columns=HEADER, level="county", parents=("state",), asked=(("state", ("10",)), ("county", ("001", "003"))),
                          sumlev="050", layout=LAYOUT)
SQUARE = '{"type":"Polygon","coordinates":[[[0,0],[2,0],[2,1],[0,1],[0,0]]]}'
ACS = ProductRef(dataset="acs/acs5", vintage=2023)


def lookup(level="county", path=(("state", "44"),)):
    """The request a lookup of ``level`` under ``path`` sends."""
    return Request(endpoint="data", product=ACS, get=("NAME",), for_=(level, ALL),
                   in_=tuple((n, ALL if c is ALL else (c,)) for n, c in path))


def row(county="001", geoid=None, state="10", value="5"):
    return (value, f"County {county}", geoid or f"0500000US{state}{county}", state, county)


def kind(outcome):
    assert isinstance(outcome, ReplyProblem), outcome
    return outcome.kind


def test_a_valid_table_passes_with_its_rows():
    out = check_table(HEADER, [row("001"), row("003")], EXPECT)
    assert isinstance(out, Checked) and not out.empty and out.rows == (row("001"), row("003")) and out.header == HEADER


def test_a_header_with_no_rows_is_checked_as_a_table_before_it_is_empty():
    assert check_table(HEADER, [], EXPECT).empty
    assert kind(check_table(("bogus",), [], EXPECT)) == "schema_mismatch"
    assert kind(check_table((), [], EXPECT)) == "malformed_reply"


@pytest.mark.parametrize(
    "header, rows, expected",
    [
        (None, [], "malformed_reply"),
        (("A", None), [], "malformed_reply"),
        (HEADER, "rows", "malformed_reply"),
        (HEADER, [row()[:-1]], "malformed_reply"),
        (HEADER, [row()[:-1] + (1,)], "malformed_reply"),
        (HEADER[:-1] + ("tract",), [row()], "schema_mismatch"),
        (HEADER + ("EXTRA",), [row() + ("x",)], "schema_mismatch"),
        (HEADER[1:], [row()[1:]], "schema_mismatch"),
        (HEADER, [row()[:-1] + (None,)], "malformed_reply"),
        (HEADER, [row()[:-2] + ("", "001")], "malformed_reply"),
        (HEADER, [row("005")], "schema_mismatch"),
        (HEADER, [row(state="44")], "schema_mismatch"),
        (HEADER, [row("001", geoid="1400000US10001")], "level_mismatch"),
        (HEADER, [row("001", geoid="0500000US10999")], "level_mismatch"),
        (HEADER, [row()[:2] + (None,) + row()[3:]], "level_mismatch"),
    ],
)
def test_each_check_names_its_failure_kind(header, rows, expected):
    assert kind(check_table(header, rows, EXPECT)) == expected


def test_codes_are_compared_exactly():
    assert kind(check_table(HEADER, [row("1")], EXPECT)) == "schema_mismatch"
    wide = ReplyExpectation(columns=HEADER, level="county", parents=("state",), asked=(("state", ("10",)), ("county", ALL)), sumlev="050")
    assert isinstance(check_table(HEADER, [row("1", geoid="0500000US101")], wide), Checked)


def test_a_repeated_column_must_hold_equal_values():
    header = HEADER + ("NAME",)
    assert isinstance(check_table(header, [row() + ("County 001",)], EXPECT), Checked)
    assert kind(check_table(header, [row() + ("Other",)], EXPECT)) == "schema_mismatch"


def test_without_a_layout_only_the_summary_level_is_checked():
    loose = ReplyExpectation(columns=HEADER, level="county", parents=("state",), asked=(), sumlev="050")
    assert isinstance(check_table(HEADER, [row("001", geoid="0500000US10999")], loose), Checked)
    assert isinstance(check_table(HEADER, [row()[:2] + (None,) + row()[3:]], loose), Checked)
    assert kind(check_table(HEADER, [row("001", geoid="9990000US10001")], loose)) == "level_mismatch"
    bare = ReplyExpectation(columns=HEADER, level="county", parents=("state",))
    assert isinstance(check_table(HEADER, [row("001", geoid="anything")], bare), Checked)


def _geoid_check(sumlev, geoid, layout=None, level="county", parents=("state",), codes=("10", "001")):
    header = ("GEO_ID",) + parents + (level,)
    expected = ReplyExpectation(columns=header, level=level, parents=parents, sumlev=sumlev, layout=layout)
    return check_table(header, [(geoid,) + codes], expected)


def test_a_three_digit_summary_level_begins_the_identifier():
    assert isinstance(_geoid_check("050", "0500000US10001"), Checked)
    assert isinstance(_geoid_check("140", "1400000US44007010100", level="tract", parents=("state", "county"),
                                   codes=("44", "007", "010100")), Checked)
    assert kind(_geoid_check("050", "0400000US10001")) == "level_mismatch"
    assert _geoid_check("050", "0400000US10001").reason == "A GEO_ID does not begin with the summary level 050."
    assert kind(_geoid_check("050", "05")) == "level_mismatch"


def test_trailing_spaces_are_not_part_of_an_identifier():
    # County Business Patterns 2011 padded each state's identifier so.
    padded = "0400000US01     "
    assert isinstance(_geoid_check("040", padded, level="state", parents=(), codes=("01",)), Checked)
    layout = IdentifierLayout("0400000US", ("state",))
    assert isinstance(_geoid_check("040", padded, layout, level="state", parents=(), codes=("01",)), Checked)
    assert kind(_geoid_check("040", "0400000US02     ", layout, level="state", parents=(), codes=("01",))) == "level_mismatch"
    assert kind(_geoid_check("040", "     ", level="state", parents=(), codes=("01",))) == "level_mismatch"


@pytest.mark.parametrize("sumlev", ["02", "03", "E60", "E33", "06V", None, ""])
def test_a_summary_level_of_any_other_form_says_nothing_about_the_identifier(sumlev):
    # Two digits (old County Business Patterns: "02" for a state), letters
    # with digits (economic and island area products), or none: the
    # identifiers the service writes for them are not known to begin with
    # them, so none is refused.
    for geoid in ("0400000US10001", "E6000US1000124", "anything"):
        assert isinstance(_geoid_check(sumlev, geoid), Checked), (sumlev, geoid)
    # A supplied layout is still checked.
    assert kind(_geoid_check(sumlev, "0500000US10002", LAYOUT)) == "level_mismatch"
    assert isinstance(_geoid_check(sumlev, "0500000US10001", LAYOUT), Checked)


def test_a_layout_makes_identifiers_from_codes():
    assert LAYOUT.geoid({"state": "10", "county": "001"}) == "0500000US10001"
    assert LAYOUT.geoid({"state": "10"}) is None


def test_a_lookup_returns_its_codes_sorted():
    assert check_lookup(("NAME", "county", "state"), [("b", "003", "44"), ("a", "001", "44")], lookup()) == ("001", "003")
    assert check_lookup(("NAME", "state", "county"), [], lookup()) == ()
    assert check_lookup(("NAME", "state"), [], lookup("state", ())) == ()


@pytest.mark.parametrize(
    "header, rows",
    [
        (("NAME", "state", "county"), [("a", "44", None)]),
        (("NAME", "state", "county"), [("a", "44", "")]),
        (("NAME", "state", "county"), [("a", "44", "001"), ("b", "44", "001")]),
        (("NAME", "state"), [("a", "44")]),
        (("NAME", "state", "county", "B01001_001E"), [("a", "44", "001", "5")]),
        (("NAME", "county", "state"), [("a", "001", "10")]),
        (("NAME", "state", "county"), [("a", "44", "001", "x")]),
        (("NAME", "state", "county", "county"), [("a", "44", "001", "003")]),
        (("NAME", "state", "county"), [("a", None, "001")]),
        ((), []),
        # a header that lacks what was asked for, with or without rows
        (("county",), [("001",)]),
        (("county",), []),
        (("NAME", "county"), []),
        (("state", "county"), []),
    ],
)
def test_a_lookup_reply_that_fails_a_check_is_malformed_never_shorter(header, rows):
    assert kind(check_lookup(header, rows, lookup())) == "malformed_reply"


def test_a_feature_needs_a_usable_geometry():
    f = feature_from_geojson("0500000US10001", SQUARE)
    assert f.bounds == (0.0, 0.0, 2.0, 1.0)
    for bad in ("null", "", "{}", '{"type":"Polygon","coordinates":[]}', "not json", None):
        assert isinstance(feature_from_geojson("g", bad), str)
    assert isinstance(feature_from_geojson("", SQUARE), str)
    # A collection is not a boundary, even one holding a polygon.
    collection = '{"type":"GeometryCollection","geometries":[{"type":"Point","coordinates":[3,4]},%s]}' % SQUARE
    assert isinstance(feature_from_geojson("g", collection), str)


def test_boundaries_as_received_are_checked_and_reconciled():
    other = '{"type":"Polygon","coordinates":[[[9,9],[10,9],[10,10],[9,9]]]}'
    features, refused = check_features([
        ("a", SQUARE), ("a", SQUARE),  # identical twice: one is kept
        ("b", "null"),  # a null geometry is no boundary
        ("c", SQUARE), ("c", other),  # two shapes: no boundary
        ("d", other), ("d", "null"),  # a usable copy and an unusable one: no boundary
        ("e", "null"), ("e", SQUARE),
    ])
    assert set(features) == {"a"} and set(refused) == {"b", "c", "d", "e"}
    assert "two different shapes" in refused["c"]


def test_only_a_reply_that_is_not_a_well_formed_table_is_retryable():
    assert check_table(HEADER, [row()[:-1]], EXPECT).retryable
    assert check_lookup(("NAME", "state", "county"), [("a", "44", None)], lookup()).retryable
    for wrong in (check_table(("bogus",), [], EXPECT), check_table(HEADER, [row("001", geoid="1400000US10001")], EXPECT)):
        assert not wrong.retryable
