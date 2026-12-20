"""A reply for a product whose rows are one per place may not name a place
twice; a microdata reply may."""

from cendat.contracts import ALL
from cendat.engine.checks import Checked, ReplyExpectation, ReplyProblem, check_table

HEADER = ("B01001_001E", "state", "county")
ROWS = (("1", "10", "001"), ("2", "10", "003"), ("1", "10", "001"))


def expectation(one_per_place):
    return ReplyExpectation(columns=HEADER, level="county", parents=("state",), asked=(("state", ("10",)), ("county", ALL)),
                            one_per_place=one_per_place)


def test_a_repeated_place_is_malformed_only_where_rows_are_one_per_place():
    problem = check_table(HEADER, ROWS, expectation(True))
    assert isinstance(problem, ReplyProblem) and problem.kind == "malformed_reply" and problem.retryable
    assert "repeats a place" in problem.reason
    assert isinstance(check_table(HEADER, ROWS, expectation(False)), Checked)
    assert isinstance(check_table(HEADER, ROWS[:2], expectation(True)), Checked)


def test_the_check_never_raises_for_odd_rows():
    for rows in ((), (("1", "10", None),), (("1", "10", "001"), ("1", "11", "001"))):
        assert isinstance(check_table(HEADER, rows, expectation(True)), (Checked, ReplyProblem))
