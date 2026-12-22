"""The checks of a table read its rows as they pass.

:class:`~cendat.engine.checks.TableCheck` is fed a table's rows a batch at
a time and asked for its verdict at the end. Whatever the batches, the
verdict is the problem the whole-table check gives: the same order, the
same kind, the same retryability, the same reason. The reference here is
the whole-table check as it was written before the fed form existed
(:func:`_reference`), kept verbatim in this file. What the fed form keeps
between batches is bounded by the number of columns, and, for a product
whose rows are one per place, by eight bytes a place.

``CENDAT_CHECK_SEED`` sets the seed of the generated tables.
"""

import os
import random
from typing import Any

import pytest

from cendat.contracts import ALL, is_code
from cendat.engine import checks as C
from cendat.engine.checks import Checked, IdentifierLayout, ReplyExpectation, ReplyProblem, TableCheck, check_table

SEED = int(os.environ.get("CENDAT_CHECK_SEED", "20261221"))


# --------------------------------------------------------------------------
# The whole-table check as it was, the reference
# --------------------------------------------------------------------------


def _shape(header: Any, rows: Any) -> Any:
    if not isinstance(header, (tuple, list)) or not header:
        return ReplyProblem("malformed_reply", "The reply has no header row.")
    if not all(isinstance(h, str) and h for h in header):
        return ReplyProblem("malformed_reply", "The reply's header holds something other than column names.")
    if not isinstance(rows, (tuple, list)):
        return ReplyProblem("malformed_reply", "The reply's rows are not a list.")
    width = len(header)
    out = []
    for r in rows:
        if not isinstance(r, (tuple, list)) or len(r) != width:
            return ReplyProblem("malformed_reply", "A row is not as long as the header.")
        if not all(c is None or isinstance(c, str) for c in r):
            return ReplyProblem("malformed_reply", "A cell is neither text nor null.")
        out.append(tuple(r))
    return tuple(header), tuple(out)


def _repeats_agree(header: tuple, rows: tuple) -> Any:
    first: dict = {}
    for i, h in enumerate(header):
        if h in first:
            j = first[h]
            if any(r[i] != r[j] for r in rows):
                return ReplyProblem("schema_mismatch", f"The repeated column {h} holds different values.")
        else:
            first[h] = i
    return None


def _code_problem(code: Any, what: str) -> Any:
    if code is None or code == "":
        return ReplyProblem("malformed_reply", f"{what} is null or empty.")
    if not is_code(code):
        return ReplyProblem("malformed_reply", f"{what} is not a geography code.")
    return None


def _reference(header: Any, rows: Any, expected: ReplyExpectation) -> Any:
    shaped = _shape(header, rows)
    if isinstance(shaped, ReplyProblem):
        return shaped
    header, rows = shaped
    names = set(header)
    wanted = set(expected.columns)
    if names != wanted:
        extra = sorted(names - wanted)
        lacking = sorted(wanted - names)
        parts = []
        if lacking:
            parts.append("without " + ", ".join(lacking[:5]))
        if extra:
            parts.append("with " + ", ".join(extra[:5]) + ", not asked for")
        return ReplyProblem("schema_mismatch", "The reply's columns are not the columns asked for: " + "; ".join(parts) + ".")
    problem = _repeats_agree(header, rows)
    if problem is not None:
        return problem
    geography = tuple(expected.parents) + (expected.level,)
    for name in geography:
        if name not in names:
            return ReplyProblem("schema_mismatch", f"The reply lacks the geography column {name}.")
    position = {h: header.index(h) for h in names}
    for name in geography:
        k = position[name]
        for r in rows:
            problem = _code_problem(r[k], f"A {name} code")
            if problem is not None:
                return problem
    for name, codes in expected.asked:
        if codes is ALL or name not in position:
            continue
        allowed = set(codes)
        k = position[name]
        for r in rows:
            if r[k] not in allowed:
                return ReplyProblem("schema_mismatch", f"The reply holds a {name} code that was not asked for.")
    if expected.one_per_place is True:
        geo = [position[n] for n in geography]
        seen: set = set()
        for r in rows:
            key = tuple(r[q] for q in geo)
            if key in seen:
                return ReplyProblem("malformed_reply", "The reply repeats a place: two rows have the same geography codes.")
            seen.add(key)
    if "GEO_ID" in position and (expected.sumlev or expected.layout is not None):
        k = position["GEO_ID"]
        geo = [position[n] for n in geography]
        for r in rows:
            geoid = r[k]
            if geoid is None:
                if expected.layout is not None:
                    return ReplyProblem("level_mismatch", "A row has no GEO_ID where the level's identifiers are known.")
                continue
            if expected.sumlev and not geoid.startswith(expected.sumlev):
                return ReplyProblem("level_mismatch", f"A GEO_ID does not begin with the summary level {expected.sumlev}.")
            if expected.layout is not None:
                own = expected.layout.geoid({n: r[q] for n, q in zip(geography, geo)})
                if own is None or geoid != own:
                    return ReplyProblem("level_mismatch", "A GEO_ID does not agree with the row's own geography codes.")
    return Checked(header, rows)


# --------------------------------------------------------------------------
# Generated tables, each with defects of several kinds in different batches
# --------------------------------------------------------------------------

LAYOUT = IdentifierLayout("1400000US", ("state", "county", "tract"))


def _table(rng):
    """A tract table and its expectation, then defects: each kind chosen at
    random, in a random row, so that several problems compete for first."""
    n = rng.choice([0, 1, 3, 40, 255, 256, 257, 600])
    measures = [f"B{k:05d}_001E" for k in range(rng.randint(1, 4))]
    header = measures + ["NAME", "GEO_ID", "state", "county", "tract"]
    if rng.random() < 0.15:
        header.insert(rng.randrange(len(header) + 1), rng.choice(header))  # a repeated column
    rows = []
    for i in range(n):
        codes = {"state": "06", "county": rng.choice(["001", "003"]), "tract": f"{i:06d}"}
        values = {m: str(rng.randrange(1000)) for m in measures}
        values.update(codes, NAME=f"Tract {i}", GEO_ID=LAYOUT.geoid(codes))
        rows.append([values[h] for h in header])
    expected = ReplyExpectation(
        columns=tuple(rng.choice([header, header, header, header[:-1], header + ["EXTRA"]])),
        level="tract",
        parents=("state", "county") if rng.random() < 0.95 else ("state", "county", "block"),
        asked=(("state", ("06",)), ("county", rng.choice([("001", "003"), ("001",), ALL])), ("tract", ALL)),
        sumlev=rng.choice([None, "1400000US", "1500000US"]),
        layout=rng.choice([None, LAYOUT]),
        one_per_place=rng.random() < 0.7,
    )
    for _ in range(rng.choice([0, 0, 1, 2, 3, 5])):
        if not rows:
            break
        r = rng.randrange(len(rows))
        row = rows[r]
        if len(row) != len(header):
            continue  # already a short row
        defect = rng.randrange(10)
        at = {h: k for k, h in reversed(list(enumerate(header)))}
        if defect == 0:
            rows[r] = row[:-1]
        elif defect == 1:
            row[rng.randrange(len(row))] = rng.choice([1, 2.5, True, ["x"]])
        elif defect == 2:
            row[at[rng.choice(["state", "county", "tract"])]] = rng.choice([None, "", " ", "x/y", "0" * 30])
        elif defect == 3:
            row[at["county"]] = "999"
        elif defect == 4:
            rows[r] = list(rows[rng.randrange(len(rows))])
        elif defect == 5:
            row[at["GEO_ID"]] = rng.choice([None, "0500000US06001", "1400000US06001999999"])
        elif defect == 6 and len(header) != len(set(header)):
            dup = [k for k, h in enumerate(header) if at[h] != k]
            row[dup[0]] = "different"
        elif defect == 7:
            row[at["state"]] = "07"
        elif defect == 8:
            rows.insert(r, list(row))
        else:
            row[at["NAME"]] = None
    return tuple(header), rows, expected


def _fed(header, rows, expected, rng, reread=True):
    check = TableCheck(header, expected, reread=(lambda: (rows,)) if reread else None)
    i = 0
    while i < len(rows) and not check.decided:
        size = rng.choice([1, 2, 7, 256, 300])
        check.feed(rows[i:i + size])
        i += size
    return check.verdict()


def _same_problem(a, b):
    if isinstance(b, Checked):
        return a is None
    return isinstance(a, ReplyProblem) and (a.kind, a.reason, a.retryable) == (b.kind, b.reason, b.retryable)


def test_fed_in_any_batches_the_verdict_is_the_whole_table_checks():
    rng = random.Random(SEED)
    kinds = set()
    for _ in range(1500):
        header, rows, expected = _table(rng)
        want = _reference(header, rows, expected)
        got = _fed(header, rows, expected, rng)
        assert _same_problem(got, want), (got, want)
        whole = check_table(header, rows, expected)
        assert whole == want if isinstance(want, ReplyProblem) else (whole.header, whole.rows) == (want.header, want.rows)
        kinds.add(type(want).__name__ if isinstance(want, Checked) else want.reason.split(":")[0][:40])
    assert len(kinds) >= 12, kinds  # every check came first in some table


def test_the_whole_table_check_wraps_the_fed_form_and_gives_what_it_gave():
    expected = ReplyExpectation(columns=("NAME", "state"), level="state")
    assert check_table(["NAME", "state"], [["a", "01"]], expected) == Checked(("NAME", "state"), (("a", "01"),))
    assert check_table(["NAME", "state"], [], expected).empty
    assert check_table([], [], expected).reason == "The reply has no header row."
    assert check_table(["NAME", "state"], "rows", expected).reason == "The reply's rows are not a list."
    assert check_table(["NAME", ""], [], expected).reason == "The reply's header holds something other than column names."
    for bad in ("abc", 5, None):
        assert isinstance(check_table(bad, [], expected), ReplyProblem)


def test_the_order_of_the_checks_is_the_order_of_the_module_docstring():
    """One table with a problem of every kind, written in the reverse of
    the checks' order (the last check's problem in the first rows) and
    hundreds of rows apart: with the first k kinds left out, the next kind
    is reported, however the rows are batched."""
    header = ("NAME", "GEO_ID", "state", "county", "county")
    expected = ReplyExpectation(columns=("NAME", "GEO_ID", "state", "county"), level="county", parents=("state",),
                                asked=(("state", ("01",)), ("county", ALL)), sumlev="0500000US",
                                layout=IdentifierLayout("0500000US", ("state", "county")), one_per_place=True)
    serial = iter(range(10_000, 99_999))

    def code():
        return f"{next(serial):05d}"

    def padding():
        return [["p", "0500000US01" + c, "01", c, c] for c in (code() for _ in range(300))]

    def defects():
        c = [code() for _ in range(8)]
        return [
            ("A cell is neither text nor null.", ["c", "x", "01", 5, "5"]),
            ("The repeated column county holds different values.", ["d", "0500000US01" + c[1], "01", c[1], c[1] + "z"]),
            ("A state code is null or empty.", ["e", "0500000US01" + c[2], "", c[2], c[2]]),
            ("A county code is not a geography code.", ["f", "x", "01", "-", "-"]),
            ("The reply holds a state code that was not asked for.", ["g", "0500000US02" + c[4], "02", c[4], c[4]]),
            ("The reply repeats a place: two rows have the same geography codes.", None),
            ("A GEO_ID does not begin with the summary level 0500000US.", ["i", "0400000US01" + c[6], "01", c[6], c[6]]),
            ("A GEO_ID does not agree with the row's own geography codes.", ["j", "0500000US01" + c[0], "01", c[7], c[7]]),
        ]

    for first in range(8):
        rows = padding()
        # The two problems of the last check are found row by row: the one
        # that comes first in it is written first.
        made = defects()[first:]
        for reason, row in made[-2:] + list(reversed(made[:-2])):
            rows.extend(padding())
            rows.append(list(rows[5]) if row is None else row)
        rows.extend(padding())
        want = _reference(header, rows, expected)
        assert want.reason == defects()[first][0], (first, want)
        for size in (1, 7, 256, len(rows)):
            check = TableCheck(header, expected, reread=lambda: (rows,))
            for i in range(0, len(rows), size):
                check.feed(rows[i:i + size])
            assert check.verdict() == want, (first, size)
    assert _reference(header, padding(), expected).rows  # the padding alone passes


def test_a_place_is_kept_as_eight_bytes_and_nothing_else_grows_with_the_rows():
    header = ("NAME", "GEO_ID", "state", "county")
    expected = ReplyExpectation(columns=header, level="county", parents=("state",),
                                asked=(("state", ("01",)), ("county", ALL)), sumlev="0500000US",
                                layout=IdentifierLayout("0500000US", ("state", "county")), one_per_place=True)
    check = TableCheck(header, expected)
    n = 20_000
    for i in range(0, n, 256):
        check.feed([(f"c{k}", f"0500000US01{k:07d}", "01", f"{k:07d}") for k in range(i, min(n, i + 256))])
    assert check.verdict() is None and check.rows == n
    places = check._places
    assert sum(len(b) for b in places) == n and {b.itemsize for b in places} == {8} and len(places) == 256
    # Everything else it keeps is per column or per kind of problem.
    for name in ("_code_bad", "_asked_bad", "_repeat_bad", "_asked", "_codes", "_repeats"):
        assert len(getattr(check, name)) <= len(header), name
    without = TableCheck(header, ReplyExpectation(columns=header, level="county", parents=("state",)))
    without.feed([("a", "x", "01", "001")] * 300)
    assert without._places is None and without.verdict() is None  # not one per place: no place is kept


def test_two_places_with_one_hash_are_told_apart_by_reading_the_rows_again(monkeypatch):
    header = ("state", "county")
    expected = ReplyExpectation(columns=header, level="county", parents=("state",), one_per_place=True)
    rows = [("01", f"{k:03d}") for k in range(600)]
    monkeypatch.setattr(C, "hash", lambda key: 7, raising=False)  # every place has the same hash
    check = TableCheck(header, expected, reread=lambda: (rows[i:i + 256] for i in range(0, 600, 256)))
    for i in range(0, 600, 256):
        check.feed(rows[i:i + 256])
    assert check.verdict() is None  # no place twice, though every hash is the same
    twice = rows + [rows[17]]
    check = TableCheck(header, expected, reread=lambda: (twice,))
    check.feed(twice)
    assert check.verdict().reason == "The reply repeats a place: two rows have the same geography codes."
    blind = TableCheck(header, expected)  # rows that cannot be read again: a repeated hash is a repeated place
    blind.feed(rows)
    assert blind.verdict().kind == "malformed_reply"


def test_a_place_repeated_across_reread_batches_is_rejected():
    header = ("state", "county")
    expected = ReplyExpectation(columns=header, level="county", parents=("state",), one_per_place=True)
    batches = [[("10", "001"), ("10", "003")], [("44", "001"), ("10", "001")]]
    check = TableCheck(header, expected, reread=lambda: iter(batches))
    for batch in batches:
        check.feed(batch)
    problem = check.verdict()
    assert problem is not None
    assert problem.kind == "malformed_reply" and "repeats a place" in problem.reason


def test_a_decided_check_stops_keeping_anything():
    header = ("state", "county")
    expected = ReplyExpectation(columns=header, level="county", parents=("state",), one_per_place=True)
    check = TableCheck(header, expected)
    check.feed([("01", "001"), ("01",), ("01", "003")])
    assert check.decided and check.rows == 2
    check.feed([("01", "005")] * 10)
    assert check.rows == 2 and check.verdict().reason == "A row is not as long as the header."
    assert TableCheck(None, expected).decided and TableCheck(["", "x"], expected).decided


@pytest.mark.parametrize("cell", [b"x", 1, 1.5, True, None, ["x"], {"a": 1}])
def test_a_cell_that_is_not_text_or_null_is_found_whatever_its_type(cell):
    header = ("state",)
    expected = ReplyExpectation(columns=header, level="state")
    check = TableCheck(header, expected)
    check.feed([("01",), (cell,)])
    want = _reference(header, [("01",), (cell,)], expected)
    assert _same_problem(check.verdict(), want)


class _Text(str):
    """A subclass of text: a cell all the same."""


def test_a_cell_of_a_subclass_of_text_is_text():
    header = ("state",)
    expected = ReplyExpectation(columns=header, level="state")
    check = TableCheck(header, expected)
    check.feed([(_Text("01"),)])
    assert check.verdict() is None
