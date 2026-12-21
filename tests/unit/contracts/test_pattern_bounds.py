"""Search patterns are a bounded kind of regular expression: what is
accepted and refused, how an iterable of patterns is read, the field length
matched, and the time budget of a search."""

import os
import random
import re
import subprocess
import sys

import pytest

from cendat.contracts import OperationCancelled, ProductRef, QueryError, VariableRecord
from cendat.contracts.catalog import (
    MATCH_LENGTH,
    MAX_PATTERN_LENGTH,
    MAX_PATTERN_WORK,
    MAX_PATTERNS,
    MAX_REPEAT_COUNT,
    MAX_UNBOUNDED_REPEATS,
    CompiledPatterns,
    SearchDeadline,
    _regex_nodes,
    compile_patterns,
    listing_filters,
    pattern_problem,
    search_records,
)
from cendat.testing import ReferenceHarness

ACS5 = ProductRef(dataset="acs/acs5", vintage=2023)
LABEL = "Estimate!!Total:!!Male:!!65 and 66 years"


def variables(labels):
    return [VariableRecord(product=ACS5, name=f"V{k:05d}", label=label) for k, label in enumerate(labels)]


def refusal(pattern):
    with pytest.raises(QueryError) as info:
        compile_patterns(pattern)
    assert info.value.codes == ("query.bad_pattern",)
    return info.value.issues[0].message


# --------------------------------------------------------------------------
# Python's parser, read in one place
# --------------------------------------------------------------------------


def test_the_parse_of_a_pattern_is_read_as_expected_on_this_python():
    # If a future Python changes its regular-expression parser, this test
    # fails here, before any pattern could be accepted by mistake.
    char = ("CHAR",)
    a, b, x, y, z = (("LIT", ord(c)) for c in "abxyz")
    assert _regex_nodes(r"\d+") == [("REPEAT", 1, None, "greedy", [char])]
    assert _regex_nodes(r"[a-z]{2,5}?") == [("REPEAT", 2, 5, "lazy", [char])]
    assert _regex_nodes(r"a*+") == [("REPEAT", 0, None, "possessive", [a])]
    assert _regex_nodes(r"^.x$") == [("AT",), char, x, ("AT",)]
    assert _regex_nodes(r"(ab)*") == [("REPEAT", 0, None, "greedy", [("GROUP", [a, b])])]
    assert _regex_nodes(r"(?>ab)") == [("ATOMIC", [a, b])]
    assert _regex_nodes(r"(?=a)(?<!b)") == [("LOOK", [a]), ("LOOK", [b])]
    assert _regex_nodes(r"(?:x|yz)") == [("BRANCH", [[x], [y, z]])]
    assert _regex_nodes(r"(a)\1") == [("GROUP", [a]), ("BACKREF",)]
    assert _regex_nodes(r"(a)(?(1)b|c)") == [("GROUP", [a]), ("CONDITIONAL",)]
    assert _regex_nodes(r"[^x]\w\s.") == [char, char, char, char]


# --------------------------------------------------------------------------
# What is accepted and refused
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern",
    [
        "Total", "^sex", r"(median|mean).*income", r"^B19\d{3}_\d+E$", r"\(2023/acs/acs5\)", r"b0[0-9]{4}[a-i]?_\d{3}e",
        r"(?=.*male)", r"(?<!fe)male", r"^(?:estimate|margin)", r"a{64}", r"\w{1,64}", r".*.*x?", r"[a-z]+:.*",
        r"(?:a|b)*",  # one character from a class, as [ab]*
        r"\bincome\b", "", r"median.*household.*income",
    ],
)
def test_ordinary_patterns_are_accepted(pattern):
    assert pattern_problem(pattern) is None
    (compiled,) = compile_patterns(pattern)
    assert compiled.pattern == pattern and compiled.flags & re.IGNORECASE


@pytest.mark.parametrize(
    "pattern, words",
    [
        (r"(ab)+", "applies to a group"),
        (r"(a|b)*", "applies to a group"),
        (r"(\w+\s?)+", "applies to a group"),
        (r"(?:ab)*", "applies to a group"),
        (r"^(([A-Za-z0-9!: ]+)*)*#$", "applies to a group"),
        (r"(?>a+)+", "applies to a group"),
        (r"(a)\1", "backreference"),
        (r"(?P<x>a)(?P=x)", "backreference"),
        (r"(a)(?(1)b|c)", "conditional group"),
        (r"(?=(?=a))", "inside another"),
        (r"(?=a(?!b))", "inside another"),
        (r"a{65}", "larger than 64"),
        (r"a{1,65}", "larger than 64"),
        (r"a{65,}", "larger than 64"),
        (r"a*b*c*d*", "more than two unbounded"),
        (r"(?=a*b)(?=b*c)(?=c*d)d*", "more than two unbounded"),
        (r".*.*.*#", "more than two unbounded"),
        (r"(?=.*b)a+b{2,}c", "more than two unbounded"),
        (r".*.*a{0,64}#", "too long to match"),
        (r"a?" * 19 + "#", "too long to match"),
    ],
)
def test_patterns_that_could_be_slow_are_refused_and_named(pattern, words):
    assert re.compile(pattern)  # each is a valid regular expression
    assert words in refusal(pattern)


def test_the_bounds_are_the_documented_numbers():
    assert (MATCH_LENGTH, MAX_UNBOUNDED_REPEATS, MAX_REPEAT_COUNT, MAX_PATTERN_WORK) == (512, 2, 64, 3 * 2**16)
    # two unbounded repetitions in a row and an optional last character fit
    # (the last item, with nothing after it, is tried once); a third
    # unbounded one in a row does not, but one at the very end is never
    # matched again and does not count
    assert pattern_problem(r".*.*x?") is None and pattern_problem(r".*.*.*x") is not None
    assert pattern_problem(r".*.*.*") is None
    doc = compile_patterns.__doc__
    for number in ("at most two", "MAX_REPEAT_COUNT", "MAX_PATTERN_WORK", "MATCH_LENGTH", "(ab)+", 'logic="all"', "Earlier versions"):
        assert number in doc


class Unread:
    """A record whose text must never be read: reading it fails the test at
    once, before any matching could start (so a wrong implementation fails
    instead of running the pattern)."""

    @property
    def label(self):
        raise AssertionError("a refused pattern reached a record")


def test_the_nested_repetition_that_stalls_python_is_refused_before_anything_is_matched():
    # Matched against the ordinary label above, this pattern takes Python's
    # matcher longer than anyone would wait; it is refused, never matched.
    with pytest.raises(QueryError) as info:
        search_records("variables", [Unread()] * 3, patterns=[r"^(([A-Za-z0-9!: ]+)*)*#$"], match_in="label")
    assert info.value.codes == ("query.bad_pattern",) and info.value.issues[0].path == ("patterns", 0)


def test_the_slowest_accepted_patterns_finish():
    """The one check that needs a real duration: the bounds are a model of
    how long Python's matcher takes, and only running it can show that the
    model holds. Each pattern is one of the slowest the bounds accept
    (each about 150 to 200 ms here), run against a field of MATCH_LENGTH
    characters built to make it backtrack. Each runs in its own child
    process, all three at once, so that a failure is a timeout rather than
    a stalled test run; the limit is generous because the point is that
    matching ends, not how fast."""
    worst = [r"a{0,64}?a{0,64}?a{0,6}?[^a]", r".*a?a?a?a?a?a?[^a]", r"(?=a{0,64}a{0,64}a{0,6}[^a])"]
    for pattern in worst:
        assert pattern_problem(pattern) is None, pattern
    code = f"import re, sys; re.compile(sys.argv[1], re.IGNORECASE).search(('a' * 2000)[:{MATCH_LENGTH}])"
    children = [subprocess.Popen([sys.executable, "-c", code, pattern]) for pattern in worst]
    try:
        for child in children:
            assert child.wait(timeout=120) == 0
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


# --------------------------------------------------------------------------
# An iterable of patterns is read once, and at most MAX_PATTERNS + 1 items
# --------------------------------------------------------------------------


def test_a_list_a_tuple_a_generator_and_an_iterator_give_the_same_result():
    records = variables(["Total population", "Median income", "Mean income"])
    for patterns in (["income", "^me"], ("income", "^me")):
        expected = [r.name for r in search_records("variables", records, patterns=patterns)]
        assert expected == ["V00001", "V00002"]
        assert [r.name for r in search_records("variables", records, patterns=iter(patterns))] == expected
        assert [r.name for r in search_records("variables", records, patterns=(p for p in patterns))] == expected


def test_the_reference_catalog_reads_an_iterator_of_patterns_once():
    h = ReferenceHarness()
    try:
        cat = h.engine.catalog
        assert len(cat.search("products", patterns=["NEVER"]).records) == 0
        assert len(cat.search("products", patterns=iter(["NEVER"])).records) == 0
        listing = cat.search("products", patterns=(p for p in ["acs"]))
        assert listing.records and dict(listing.filters)["patterns"] == '["acs"]'
        assert len(listing.records) == len(cat.search("products", patterns=["acs"]).records)
    finally:
        h.close()


def test_an_endless_iterable_of_patterns_is_refused_after_one_too_many():
    taken = []

    def endless():
        while True:
            if len(taken) > MAX_PATTERNS + 5:  # bounded: wrong code fails here instead of looping
                raise AssertionError("took too many patterns")
            taken.append(1)
            yield "a"

    with pytest.raises(QueryError) as info:
        compile_patterns(endless())
    assert info.value.codes == ("query.bad_pattern",) and len(taken) == MAX_PATTERNS + 1
    assert len(compile_patterns(iter(["a"] * MAX_PATTERNS))) == MAX_PATTERNS


def test_what_was_compiled_is_kept_and_reused():
    compiled = compile_patterns(iter(["a", "b"]))
    assert isinstance(compiled, CompiledPatterns) and compiled.texts == ("a", "b")
    assert compile_patterns(compiled) is compiled
    assert dict(listing_filters(patterns=compiled))["patterns"] == '["a", "b"]'
    assert compile_patterns(None) == () and compile_patterns(None).texts == ()
    with pytest.raises(QueryError):
        compile_patterns(type("NotIterable", (), {"__iter__": lambda self: 5})())


# --------------------------------------------------------------------------
# What is matched, and the time budget
# --------------------------------------------------------------------------


def test_a_pattern_sees_only_the_first_characters_of_a_field():
    records = variables(["x" * (MATCH_LENGTH - 1) + "END", "x" * (MATCH_LENGTH - 3) + "END"])
    assert [r.name for r in search_records("variables", records, patterns="END")] == ["V00001"]


class Clock:
    """A clock that moves ``step`` seconds every time it is read."""

    def __init__(self, step):
        self.step = step
        self.now = 0.0

    def __call__(self):
        self.now += self.step
        return self.now


def test_a_search_stops_when_its_time_budget_is_used_up():
    records = variables([LABEL] * 10)
    with pytest.raises(QueryError) as info:
        search_records("variables", records, patterns="total", clock=Clock(0.5), budget=2.0)
    assert info.value.codes == ("query.pattern_too_slow",) and info.value.issues[0].field == "variables"
    # with time to spare every record is matched
    assert len(search_records("variables", records, patterns="total", clock=Clock(0.001), budget=2.0)) == 10
    # no pattern: nothing is matched, so no budget applies
    assert len(search_records("variables", records, clock=Clock(100.0), budget=2.0)) == 10


def test_records_that_do_not_match_use_up_the_budget_too():
    records = variables(["no"] * 10)
    with pytest.raises(QueryError) as info:
        search_records("variables", records, patterns="total", clock=Clock(0.5), budget=2.0)
    assert info.value.codes == ("query.pattern_too_slow",)


def test_the_budget_counts_from_the_start_of_the_search_and_defaults_to_two_seconds():
    clock = Clock(0.0)
    deadline = SearchDeadline(clock=clock)
    clock.now = 1.99
    deadline.check()
    clock.now = 2.01
    with pytest.raises(QueryError):
        deadline.check()


def test_cancellation_is_still_checked_between_records():
    class Cancelled:
        cancelled = True

    with pytest.raises(OperationCancelled):
        search_records("variables", variables([LABEL]), patterns="total", cancel=Cancelled())


# --------------------------------------------------------------------------
# pattern_problem judges anything, as a user types, and is the only judge
# --------------------------------------------------------------------------

MARKER = "MarkerTextMarkerTextMarkerTextMarkerText"  # 40 characters
SEED = int(os.environ.get("CENDAT_PATTERN_SEED", "20261220"))


@pytest.mark.parametrize(
    "pattern, words",
    [
        ("[", "not a valid regular expression: unterminated character set at position 0"),
        ("(", "not a valid regular expression"),
        ("a{2,1}", "not a valid regular expression"),
        ("(?<=a*)b", "not a valid regular expression"),
        ("*", "not a valid regular expression"),
        ("(?P<" + MARKER, "not a valid regular expression"),
        ("(?P=" + MARKER + ")", "not a valid regular expression"),
        ("\\" + MARKER[0].lower() + MARKER, "not a valid regular expression"),
        ("(?" + MARKER + ")", "not a valid regular expression"),
        ("(" * 600 + ")" * 600, ""),
        ("x" * (MAX_PATTERN_LENGTH + 1), "at most"),
        (5, "a pattern is text"),
        (None, "a pattern is text"),
        (b"abc", "a pattern is text"),
        (["a"], "a pattern is text"),
    ],
)
def test_pattern_problem_never_raises_and_says_why(pattern, words):
    problem = pattern_problem(pattern)
    assert isinstance(problem, str) and words in problem
    assert MARKER not in problem


def test_pattern_problem_accepts_what_compile_patterns_accepts():
    assert pattern_problem("") is None and pattern_problem("income") is None


@pytest.mark.filterwarnings("ignore:Possible nested set:FutureWarning")  # Python warns on "[[" and similar
def test_pattern_problem_and_compile_patterns_agree_on_random_strings():
    rng = random.Random(SEED)
    alphabet = list("ab.*+?|()[]{}^$\\-,0123456789dws:=!<>P") + ["(?:", "(?=", "(?<=", "(?!", "{1,", "\\d", "\\1"]
    for _ in range(400):
        p = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 24)))
        problem = pattern_problem(p)
        try:
            compile_patterns([p])
        except QueryError as exc:
            assert problem is not None, p
            assert exc.codes == ("query.bad_pattern",) and problem in exc.issues[0].message
        else:
            assert problem is None, (p, problem)
