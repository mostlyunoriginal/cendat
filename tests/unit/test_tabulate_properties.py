"""Properties of ``cendat.tabulate`` on generated results.

Each case is a result of three sets (two vintages of one product and one
of another product) with random cells: nulls everywhere, whole and
fractional weights, negative weights, a null weight now and then. The
checks are computed independently from the result's records.
"""

from __future__ import annotations

import random
from fractions import Fraction

import pytest

from cendat.contracts.filters import parse_where

from tabulate_kit import S, make, table  # noqa: F401  (make is a fixture)

SEEDS = range(8)
WHERES = (None, "A >= 2", ["A > 0", "T in ['a', 'b']"], "'a' in T", "A / F > 0.5")


def tabulate(*args, **kwargs):
    from cendat.tabulate import tabulate as run

    return run(*args, **kwargs)


def generated(make, seed):
    rng = random.Random(seed)

    def cell(make_value, null=0.15):
        return None if rng.random() < null else make_value()

    def rows(n):
        return [
            (
                cell(lambda: rng.choice(["s1", "s2", "s3"]), 0.1),
                cell(lambda: rng.randint(-1, 4)),
                cell(lambda: rng.choice([0.5, 1.25, 2.0, -0.75, 3.0])),
                cell(lambda: rng.choice(["a", "b", "ab", "c"])),
                cell(lambda: rng.choice([0.1, 0.2, 0.3, 1.5, -0.4, 7.0]), 0.1),
                cell(lambda: rng.randint(-3, 9), 0.1),
            )
            for _ in range(n)
        ]

    columns = "G:string A:int F:float T:string W:float K:int"
    return make(
        S(columns, rows(rng.randint(0, 30)), vintage=2022),
        S(columns, rows(rng.randint(1, 30)), vintage=2023),
        S(columns, rows(rng.randint(1, 30)), vintage=2023, dataset="acs/acs1"),
    )


def used_records(result, where, sets=None):
    """The records of the sets used that pass ``where``."""
    condition = parse_where(where) if where is not None else None
    out = []
    for record in result.to_records(sets=sets):
        if condition is None or condition.evaluate(record):
            out.append(record)
    return out


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("weight", [None, "W", "K"])
def test_the_counts_add_up_to_the_rows_used(make, seed, weight):
    r = generated(make, seed)
    rng = random.Random(seed)
    where = rng.choice(WHERES)
    t = tabulate(r, "A", "T", strat_by="G", weight_var=weight, where=where)
    records = used_records(r, where)
    if weight is None:
        assert sum(row[3] for row in t.rows) == len(records)  # columns G, A, T, n, ...
        return
    weights = [rec[weight] for rec in records]
    assert t.excluded == (("null_weight", weights.count(None)),)
    exact = sum((Fraction(w) for w in weights if w is not None), Fraction(0))
    assert sum(row[3] for row in t.rows) == pytest.approx(float(exact), abs=1e-9)


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("weight", [None, "W", "K"])
def test_within_a_stratum_pct_adds_to_100_and_the_last_cumn_is_the_total(make, seed, weight):
    r = generated(make, seed)
    t = tabulate(r, "A", strat_by="G", weight_var=weight)
    records = used_records(r, None)
    strata = {}
    for row in t.rows:
        strata.setdefault(row[0], []).append(row)
    for stratum, rows in strata.items():
        if weight is None:
            total = sum(1 for rec in records if rec["G"] == stratum)
        else:
            total = sum((Fraction(rec[weight]) for rec in records if rec["G"] == stratum and rec[weight] is not None),
                        Fraction(0))
            total = total if weight == "K" else float(total)
        assert rows[-1][4] == total  # cumn
        if total == 0:
            assert all(row[3] is None and row[5] is None for row in rows)
            continue
        assert sum(row[3] for row in rows) == pytest.approx(100.0, rel=1e-9, abs=1e-9)
        assert rows[-1][5] == 100.0  # cumpct, exactly
        running = 0
        for row in rows:
            running += row[2]
            assert row[4] == pytest.approx(running, rel=1e-12, abs=1e-12)


@pytest.mark.parametrize("seed", SEEDS)
def test_reordering_the_sets_does_not_change_the_table(make, seed):
    r = generated(make, seed)
    for kwargs in ({}, {"weight_var": "W"}, {"weight_var": "W", "weight_div": 3}, {"strat_by": "G", "where": "A >= 1"}):
        forward = tabulate(r, "T", "A", sets=[0, 1, 2], **kwargs)
        backward = tabulate(r, "T", "A", sets=[2, 0, 1], **kwargs)
        assert table(forward) == table(backward)
        assert forward.sets == (0, 1, 2) and backward.sets == (2, 0, 1)


@pytest.mark.parametrize("seed", SEEDS)
def test_tabulating_twice_gives_equal_tables_and_leaves_the_result_as_it_was(make, seed):
    r = generated(make, seed)
    before = list(r.to_records())
    held = r.held_bytes
    first = tabulate(r, "A", "T", strat_by="G", weight_var="W", where="A / F > 0.5")
    second = tabulate(r, "A", "T", strat_by="G", weight_var="W", where="A / F > 0.5")
    assert first == second
    assert list(r.to_records()) == before
    assert r.held_bytes == held


@pytest.mark.parametrize("seed", SEEDS)
def test_the_rows_are_in_order_and_each_category_appears_once(make, seed):
    r = generated(make, seed)
    t = tabulate(r, "A", "T", strat_by="G")

    def key(row):
        return tuple((v is None, 0 if v is None else v) for v in row[:3])

    keys = [key(row) for row in t.rows]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
