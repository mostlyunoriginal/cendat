"""Two cases the engine cannot be made to produce, on a minimal in-memory
double of what ``tabulate`` reads of a result: a set whose schema was never
learned, and a set with a repeated column name. Every other test uses real
results."""

from __future__ import annotations

import pytest

from cendat.contracts import ConversionError
from cendat.contracts import errors as E
from cendat.contracts.convert import column_keys

from tabulate_kit import DoubleResult, DoubleSet


def tabulate(*args, **kwargs):
    from cendat.tabulate import tabulate as run

    return run(*args, **kwargs)


def left_out_code():
    from cendat.tabulate import LEFT_OUT_CODE

    return LEFT_OUT_CODE


def test_a_set_whose_schema_was_never_learned_is_left_out():
    r = DoubleResult(DoubleSet([("A", "int")], [(1,), (2,), (2,)], vintage=2023),
                     DoubleSet(None, vintage=2022))
    t = tabulate(r, "A")
    # set 0 alone: 1 once, 2 twice; N = 3
    assert t.sets == (0,) and t.rows == ((1, 1, 100 / 3, 1, 100 / 3), (2, 2, 200 / 3, 3, 100.0))
    (notice,) = t.notices
    assert notice.code == left_out_code() and "Set 1" in notice.message


def test_a_set_whose_schema_was_never_learned_alone_lacks_every_column():
    r = DoubleResult(DoubleSet([("A", "int")], [(1,)], vintage=2023), DoubleSet(None, vintage=2022))
    with pytest.raises(ConversionError) as info:
        tabulate(r, "A", sets=[1])
    assert info.value.codes == (E.CONVERT_FAILED,)


def test_a_repeated_column_name_is_tabulated_by_its_key():
    columns = [("X", 1, "string"), ("X", 2, "string")]
    r = DoubleResult(DoubleSet(columns, [("a", "p"), ("a", "q"), ("b", "q")]))
    assert column_keys([c for c in r.view().columns if c.role != "context"]) == ("X", "X__2")
    # X: a twice, b once. X__2 (the second X): p once, q twice.
    assert tabulate(r, "X").rows == (("a", 2, 200 / 3, 2, 200 / 3), ("b", 1, 100 / 3, 3, 100.0))
    assert tabulate(r, "X__2").rows == (("p", 1, 100 / 3, 1, 100 / 3), ("q", 2, 200 / 3, 3, 100.0))


def test_a_real_column_named_like_a_key_keeps_its_name():
    columns = [("X", 1, "string"), ("X", 2, "string"), ("X__2", 1, "int")]
    r = DoubleResult(DoubleSet(columns, [("a", "p", 7), ("b", "p", 8)]))
    # the real X__2 keeps its name; the second X takes X__2_
    assert column_keys([c for c in r.view().columns if c.role != "context"]) == ("X", "X__2_", "X__2")
    assert tabulate(r, "X").rows == (("a", 1, 50.0, 1, 50.0), ("b", 1, 50.0, 2, 100.0))
    assert tabulate(r, "X__2_").rows == (("p", 2, 100.0, 2, 100.0),)
    assert tabulate(r, "X__2").rows == ((7, 1, 50.0, 1, 50.0), (8, 1, 50.0, 2, 100.0))
