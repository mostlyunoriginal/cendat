"""The work a search pattern can cause on one field is bounded before it is
matched: the number of ways the matcher can try, counted from the
pattern's structure (alternatives multiply in a sequence and add at the
end; an optional group without repetition is allowed), weighed by what a
way costs.

Every test that matches a pattern against a field built to be slow does
it in a child process that the test kills after a fixed time, so an
analyzer that wrongly accepts a pattern fails the test instead of holding
the interpreter. Tests of what ``pattern_problem`` says match nothing."""

import json
import queue
import random
import subprocess
import sys
import threading

import pytest

from cendat.contracts import QueryError
from cendat.contracts import catalog as C
from cendat.contracts.catalog import MATCH_LENGTH, MAX_PATTERN_WORK, compile_patterns, pattern_problem, search_records
from cendat.contracts.query import MAX_CODES_PER_CLAUSE
from cendat.contracts.ids import LevelRef

#: Seconds one search may take in the child process before the test kills
#: it and fails. The bound is set so that the slowest accepted pattern
#: takes about 200 ms where it was measured; this limit only says that
#: matching ends, on any machine the tests run on.
LIMIT = 5.0

SEED = 20261220


# --------------------------------------------------------------------------
# What is accepted and refused (nothing is matched)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern",
    [
        r"(median|mean).*income",
        r"median.*household.*income",
        r"median.*?household.*?income",
        r"(?:household )?income",
        r"median.*income|mean.*income|total.*income",
        r"^B19013_\d{3}E$",
        r"income|earnings|wages|salary",
        r"(?i)poverty",
        r"\bage\b.*\bsex\b",
        r"(?:a|b)*",
        r".*.*x?",  # the last repetition is tried once: nothing follows it
        r"(?:median |mean )?(?:household |family )?income",
        # wildcards written out of habit at the start or the end cost nothing
        r".*income.*poverty",
        r".*income.*",
        r"^.*median.*household.*income.*$",
        r".*poverty",
        r"income.*",
        r"(?i).*median household income.*",
        r".*(median|mean).*income.*",
    ],
)
def test_everyday_patterns_are_accepted(pattern):
    assert pattern_problem(pattern) is None
    assert len(compile_patterns(pattern)) == 1


@pytest.mark.parametrize(
    "pattern, words",
    [
        ("(a|aa)" * 18 + "z", "alternatives"),
        ("(a|aa)" * 30 + "z", "alternatives"),
        ("(a|a)" * 20 + "x", "alternatives"),
        ("((a|aa)(a|aa)|(aa|a)(aa|a))" * 8 + "z", "alternatives"),  # nested: the product passes the bound
        (("(?:" + "|".join("a" * k for k in range(1, 9)) + ")") * 6 + "z", "alternatives"),
        (r".*.*.*x", "more than two unbounded"),
        (r".*a.*b.*c.*d", "more than two unbounded"),  # a habitual first wildcard leaves three between words
        (r"x.*.*.*y", "more than two unbounded"),
        (r"^.*.*x", "too long to match"),
        (r"(?=a*b)(?=b*c)(?=c*d)e", "more than two unbounded"),
        (r"(?=.*x)a+b{2,}c", "more than two unbounded"),
        (r"(ab)+", "applies to a group"),
        (r"(a?){30}a{30}", "applies to a group"),
        (r"(?:(?:ab)?c)?", "applies to a group"),  # an optional group inside an optional group
        (r"(?:a+b)?", "applies to a group"),  # an optional group holding a repetition
        (r".*.*a{64}x", "too long to match"),  # a fixed count costs every way it checks
        (r".*.*x", "too long to match"),  # two wildcards and nothing to start from
        (r"a{0,64}a{0,64}a{0,64}x", "too long to match"),
        ("a?" * 19 + "x", "too long to match"),
    ],
)
def test_patterns_that_could_be_slow_are_refused_without_matching(pattern, words):
    problem = pattern_problem(pattern)
    assert problem is not None and words in problem, problem


@pytest.mark.parametrize(
    "written, matched",
    [
        (".*income.*poverty", "income.*poverty"),
        (".*?income", "income"),
        ("^.*median.*household.*income.*$", "median.*household.*income"),
        ("(?i).*median household income.*", "(?i)median household income.*"),
        ("income.*$", "income"),
        (".*", ""),
        (r"\.*$", r"\.*$"),  # an escaped dot is not a wildcard
        (".*.*x", ".*.*x"),  # a wildcard followed by another is kept (and the pattern refused)
        ("^.*x+", "^.*x+"),
    ],
)
def test_a_habitual_wildcard_is_left_out_of_what_is_matched(written, matched):
    assert C._habitual_wildcards(written, C._regex_nodes(written))[1] == matched


def test_leaving_a_habitual_wildcard_out_gives_the_same_answer():
    fields = ["median household income", "income below poverty", "Poverty", "x", "", "household median income",
              "income\npoverty", "median income", "mean income of households"]
    patterns = [".*income.*poverty", "^.*median.*household.*income.*$", ".*(median|mean).*income.*", "income.*$",
                "(?i).*median household income.*", ".*?poverty", "^.*income"]
    for pattern in patterns:
        (compiled,) = compile_patterns(pattern)
        written = C.re.compile(pattern, C.re.IGNORECASE)
        for field in fields:
            one_line = field.replace("\n", " ")
            assert C.pattern_search(compiled, field) == (written.search(one_line) is not None), (pattern, field)


def test_a_field_is_matched_as_one_line():
    (compiled,) = compile_patterns("income poverty")
    assert C.pattern_search(compiled, "income\npoverty")


def test_a_pattern_refused_for_its_alternatives_says_what_to_do():
    problem = pattern_problem("(a|aa)" * 18 + "z")
    assert "fewer alternatives in a row" in problem and 'separate patterns with logic="any"' in problem


def test_alternatives_at_the_end_add_and_in_a_row_multiply():
    one = "a.*b"
    assert pattern_problem("|".join([one] * 100)) is None  # tried one after another
    assert pattern_problem("(?:a|aa)" * 12 + "z") is None
    assert pattern_problem("(?:a|aa)" * 18 + "z") is not None


class Unread:
    """A record whose text must never be read."""

    @property
    def label(self):
        raise AssertionError("a refused pattern reached a record")


def test_the_slow_alternation_is_refused_before_any_record_is_read():
    with pytest.raises(QueryError) as info:
        search_records("variables", [Unread()] * 3, patterns=["(a|aa)" * 18 + "z"], match_in="label")
    assert info.value.codes == ("query.bad_pattern",)


def test_the_bound_is_a_documented_number():
    assert MAX_PATTERN_WORK == 3 * 2**16
    doc = compile_patterns.__doc__
    for words in ("MAX_PATTERN_WORK", "set by measurement", "an alternation gives the sum", "optional", 'logic="any"'):
        assert words in doc


# --------------------------------------------------------------------------
# Matching, in a child process the test kills after LIMIT seconds
# --------------------------------------------------------------------------

_CHILD = r"""
import json, re, sys, time
for line in sys.stdin:
    pattern, field = json.loads(line)
    regex = re.compile(pattern, re.IGNORECASE)
    start = time.perf_counter()
    regex.search(field[:%d])
    print(json.dumps(time.perf_counter() - start), flush=True)
""" % MATCH_LENGTH


def _timed(cases: list) -> list:
    """Seconds each ``(pattern, field)`` search takes, run one after another
    in a child process. A search that takes longer than LIMIT seconds kills
    the child and fails the test, naming the pattern."""
    child = subprocess.Popen([sys.executable, "-c", _CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    lines: queue.Queue = queue.Queue()
    reader = threading.Thread(target=lambda: [lines.put(line) for line in child.stdout], daemon=True)
    reader.start()
    out = []
    try:
        for pattern, field in cases:
            child.stdin.write(json.dumps([pattern, field]) + "\n")
            child.stdin.flush()
            try:
                out.append(float(lines.get(timeout=LIMIT)))
            except queue.Empty:
                pytest.fail(f"searching with {pattern!r} took more than {LIMIT} s")
    finally:
        child.kill()
        child.wait()
    return out


def _timed_in_parallel(cases: list, workers: int = 4) -> list:
    chunks = [cases[k::workers] for k in range(workers)]
    results: list = [None] * workers
    errors: list = []

    def run(k):
        try:
            results[k] = _timed(chunks[k])
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(k,)) for k in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    out = [None] * len(cases)
    for k in range(workers):
        out[k::workers] = results[k]
    return out


A = "a" * MATCH_LENGTH

#: The costliest pattern the bound accepts, per kind of construct, with the
#: field that makes it backtrack most (measured: about 120 to 190 ms each
#: where the bound was set).
SLOWEST_ACCEPTED = [
    (r"a{0,64}?a{0,64}?a{0,6}?[^a]", A),
    (r".*a?a?a?a?a?a?[^a]", A),
    (r"a*\w{0,58}a{2}z", A),
    (r"a{0,64}a{0,64}a{35}[^a]", A),
    ("a??" * 13 + "[^a]", A),
    ("(?:aa)?" * 12 + "[^a]", A),
    ("|".join(["a.*z"] * 150), A),
    (r"ab.*.*x", "ab" * (MATCH_LENGTH // 2)),
    (r"median.*household.*income", "medianhousehold" * 35),
    # wildcards written out of habit, each with its worst field
    (r".*income.*poverty", "income" * 86),
    (r".*income.*", "income" * 86),
    (r"^.*median.*household.*income.*$", "medianhousehold" * 35),
    (r".*poverty", "povert" * 86),
    (r"income.*", "income" * 86),
    (r"(?i).*median household income.*", "median " * 74),
    (r".*(median|mean).*income.*", "meanmedian" * 52),
]


def _as_matched(cases: list) -> list:
    """The cases with each pattern as :func:`compile_patterns` matches it
    (a habitual wildcard left out), fields read as one line."""
    return [(compile_patterns(p)[0].pattern, f.replace("\n", " ")) for p, f in cases]


def test_the_slowest_accepted_patterns_finish():
    for pattern, _ in SLOWEST_ACCEPTED:
        assert pattern_problem(pattern) is None, pattern
    seconds = _timed_in_parallel(_as_matched(SLOWEST_ACCEPTED))
    slowest = max(zip(seconds, (p for p, _ in SLOWEST_ACCEPTED)))
    print(f"slowest accepted: {slowest[1][:60]!r} in {slowest[0] * 1000:.0f} ms")


def _generated(rng: random.Random, depth: int = 0) -> str:
    """A pattern from a small grammar: literals, classes, '.', repetitions,
    alternations and optional groups, over the letters a and b."""
    atoms = ["a", "b", "ab", "aa", ".", "[ab]", r"\w", "[^z]"]
    repeats = ["", "", "*", "+", "?", "*?", "{0,3}", "{2}", "{1,8}", "{0,64}", "{0,64}?", "{5}"]
    items = []
    for _ in range(rng.randint(1, 6)):
        kind = rng.random()
        if kind < 0.6 or depth >= 2:
            atom = rng.choice(atoms)
            repeat = rng.choice(repeats)
            items.append((f"(?:{atom})" if len(atom) > 1 and atom[0] != "[" and atom[0] != "\\" and repeat else atom) + repeat)
        elif kind < 0.8:
            branches = [_generated(rng, depth + 1) for _ in range(rng.randint(2, 4))]
            items.append("(?:" + "|".join(branches) + ")")
        elif kind < 0.85:
            # the same small alternation many times in a row
            group = "(?:" + "|".join(rng.sample(["a", "aa", "aaa", "b", "ab", "[ab]"], rng.randint(2, 3))) + ")"
            items.append(group * rng.randint(2, 24))
        else:
            items.append("(?:" + "".join(rng.choice(["a", "b", "ab", "[ab]"]) for _ in range(rng.randint(1, 3))) + ")?")
    return "".join(items)


def _slow_fields(pattern: str) -> list:
    """Fields made to be slow for a pattern over a and b: long runs of the
    characters its parts share, with and without a last character that
    lets it end."""
    runs = ["a" * MATCH_LENGTH, "ab" * (MATCH_LENGTH // 2), ("aab" * MATCH_LENGTH)[:MATCH_LENGTH]]
    return runs + [run[:-1] + "z" for run in runs]


def test_every_generated_pattern_the_bound_accepts_finishes():
    rng = random.Random(SEED)
    accepted = []
    while len(accepted) < 120:
        body = _generated(rng)
        pattern = body + rng.choice(["z", "[^ab]", ""])
        if rng.random() < 0.3:  # wildcards written out of habit
            pattern = rng.choice([".*", ".*?", "^.*", ""]) + pattern + rng.choice([".*", ".*$", ""])
        if pattern_problem(pattern) is None:
            accepted.append(pattern)
    cases = _as_matched([(p, field) for p in accepted for field in _slow_fields(p)])
    seconds = _timed_in_parallel(cases)
    slowest = max(zip(seconds, (p for p, _ in cases)))
    print(f"slowest of {len(cases)} searches: {slowest[1][:60]!r} in {slowest[0] * 1000:.0f} ms")


def test_the_generator_also_makes_patterns_the_bound_refuses():
    # the property above is not empty: the grammar reaches the bound
    rng = random.Random(SEED)
    problems = [pattern_problem(_generated(rng) + "z") for _ in range(400)]
    assert any(p and "too long to match" in p for p in problems)
    assert any(p is None for p in problems)


# --------------------------------------------------------------------------
# A list of codes in ``within`` is read once, and one item too many refused
# --------------------------------------------------------------------------

COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))


def test_within_reads_a_list_of_codes_once_and_refuses_one_too_many():
    taken = []

    def endless():
        while True:
            if len(taken) > MAX_CODES_PER_CLAUSE + 5:  # bounded: wrong code fails here instead of looping
                raise AssertionError("took too many codes")
            taken.append(1)
            yield "10"

    with pytest.raises(QueryError) as info:
        C.normalize_within(COUNTY, {"state": endless()})
    assert info.value.codes == ("query.too_large",) and len(taken) == MAX_CODES_PER_CLAUSE + 1
    with pytest.raises(QueryError) as info:
        C.normalize_within(COUNTY, {"state": ["10"] * (MAX_CODES_PER_CLAUSE + 9)})
    assert info.value.codes == ("query.too_large",)
    assert C.normalize_within(COUNTY, {"state": ["10"] * MAX_CODES_PER_CLAUSE}) == (("state", ("10",)),)
