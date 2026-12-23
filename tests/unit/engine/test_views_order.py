"""A view orders its own rows: by one or more columns, numbers as numbers
and text as text, stable, nulls then absent cells last, in bounded steps
that a cancel, a progress function and a close can each stop."""

import random
from array import array

import pytest

from cendat.contracts import OperationCancelled, OrderKey, QueryError, RunStateError
from cendat.engine import CancelToken
from cendat.engine import store

from .test_store import make_set, other_set, result_of
from .test_views_reads import big_set


def expected(view, keys, rows=None):
    """The order by a plain stable sort, key by key, least significant first."""
    order = list(range(view.n_rows)) if rows is None else list(rows)
    for key in reversed(keys):
        column, descending = (key.column, key.descending) if isinstance(key, OrderKey) else (key, False)
        values = view.column(column, typed=True)
        present = view.present(column)
        valued = [i for i in order if present[i] and values[i] is not None]
        nulls = [i for i in order if present[i] and values[i] is None]
        absent = [i for i in order if not present[i]]
        valued.sort(key=values.__getitem__, reverse=descending)
        order = valued + nulls + absent
    return order


@pytest.fixture(params=[False, True], ids=["one-call", "many-steps"])
def small_steps(request, monkeypatch):
    """Orders the data in one call, or in steps of a few rows: buckets,
    splitters, recursion into a bucket that is still too large."""
    if request.param:
        monkeypatch.setattr(store, "ORDER_STEP", 16)
    return request.param


@pytest.mark.parametrize("keys", [
    ["POP"], ["RATE"], [2], ["GEO_ID"], ["state"], ["county"],
    [OrderKey(column="POP", descending=True)], [OrderKey(column=2, descending=True)],
    ["county", OrderKey(column="POP", descending=True)], [OrderKey(column="county", descending=True), 2, "RATE"],
])
def test_the_order_is_a_stable_sort_with_missing_values_last(small_steps, keys):
    r = result_of([big_set(600)])
    v = r.view()
    got = v.order(keys)
    assert isinstance(got, array) and got.typecode == "I"
    assert list(got) == expected(v, keys)
    r.close()


def test_absent_cells_come_after_nulls_and_context_columns_order_by_set(small_steps):
    r = result_of([make_set(), other_set(), big_set(40, seed=9)])
    v = r.view()
    for keys in (["EXTRA"], [OrderKey(column="EXTRA", descending=True)], ["vintage"], ["product_ctx", "POP"],
                 [OrderKey(column="POP", descending=True)]):
        assert list(v.order(keys)) == expected(v, keys), keys
    r.close()


def test_rows_orders_only_those_rows_in_their_order_for_ties(small_steps):
    r = result_of([big_set(300)])
    v = r.view()
    rows = [i for i in range(300, 0, -3) if i < 300]
    assert list(v.order(["state"], rows=rows)) == rows  # one state: ties keep the order given
    assert list(v.order(["POP", "county"], rows=array("I", rows))) == expected(v, ["POP", "county"], rows)
    assert list(v.order(["POP"], rows=[])) == [] and list(v.order([])) == list(range(300))
    r.close()


def test_bad_keys_and_rows_are_refused_before_any_work():
    r = result_of([make_set()])
    v = r.view()
    for keys, code in ((["nope"], "query.bad_value"), ([99], "query.bad_value"), (None, "query.bad_value"),
                       (["POP"] * (store.MAX_ORDER_KEYS + 1), "query.too_large")):
        with pytest.raises(QueryError) as info:
            v.order(keys)
        assert info.value.codes == (code,)
    for rows, code in (([0, 7], "query.bad_value"), (iter([0]), "query.bad_value"), (list(range(8)), "query.too_large"),
                       (["0"], "query.bad_value")):
        with pytest.raises(QueryError) as info:
            v.order(["POP"], rows=rows)
        assert info.value.codes == (code,)
    with pytest.raises(QueryError):
        v.order(["POP"], cancel=object())
    with pytest.raises(QueryError):
        v.order(["POP"], progress=5)
    with pytest.raises(ValueError):
        OrderKey(column=1.5)
    r.close()


def test_progress_is_reported_and_reaches_the_total(monkeypatch):
    monkeypatch.setattr(store, "PROGRESS_INTERVAL", 0.0)
    monkeypatch.setattr(store, "ORDER_STEP", 64)
    r = result_of([big_set(1000)])
    seen = []
    order = r.view().order(["POP", 6], progress=lambda done, total: seen.append((done, total)))
    assert len(order) == 1000 and len(seen) > 10
    totals = {t for _, t in seen}
    assert len(totals) == 1 and seen[-1][0] == seen[-1][1] > 0
    assert all(a[0] <= b[0] for a, b in zip(seen, seen[1:]))
    r.close()


def test_progress_is_called_at_most_about_twenty_times_a_second(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(store.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(store, "ORDER_STEP", 64)
    r = result_of([big_set(1000)])
    seen = []
    r.view().order(["POP"], progress=lambda done, total: seen.append(done))
    assert len(seen) == 2  # the first report and the last: no time passed between steps
    clock[0] = 0.0
    seen.clear()

    def tick(done, total):
        seen.append(done)

    original = store.Pacer.step

    def step(self, amount=0.0):
        clock[0] += 0.01  # ten milliseconds a step
        return original(self, amount)

    monkeypatch.setattr(store.Pacer, "step", step)
    r.view().order(["POP"], progress=tick)
    steps = len(seen)
    assert 2 < steps and steps <= 2 + clock[0] / store.PROGRESS_INTERVAL + 1
    r.close()


def test_a_cancel_stops_the_ordering_at_its_next_step(monkeypatch):
    monkeypatch.setattr(store, "ORDER_STEP", 32)
    r = result_of([big_set(1000)])
    token = CancelToken()
    steps = []
    original = store.Pacer.step

    def step(self, amount=0.0):
        steps.append(1)
        if len(steps) == 40:
            token.cancel()
        return original(self, amount)

    monkeypatch.setattr(store.Pacer, "step", step)
    with pytest.raises(OperationCancelled) as info:
        r.view().order([6], cancel=token)
    assert info.value.codes == ("operation.cancelled",) and len(steps) == 40
    assert r._scratch == 0
    r.close()


def test_an_exception_from_progress_ends_the_ordering_and_is_raised_as_it_was(monkeypatch):
    monkeypatch.setattr(store, "PROGRESS_INTERVAL", 0.0)

    class Stop(ValueError):
        pass

    def progress(done, total):
        if done:
            raise Stop("enough")

    r = result_of([big_set(500)])
    with pytest.raises(Stop, match="enough"):
        r.view().order(["POP"], progress=progress)
    assert r._scratch == 0
    r.close()


def test_what_the_ordering_builds_is_counted_while_it_runs(monkeypatch):
    monkeypatch.setattr(store, "PROGRESS_INTERVAL", 0.0)
    monkeypatch.setattr(store, "ORDER_STEP", 64)
    r = result_of([big_set(2000)])
    idle = r.held_bytes
    during = []
    r.view().order([6], progress=lambda done, total: during.append(r.held_bytes))
    assert max(during) >= idle + 2000 * store.ORDER_ROW_BYTES
    assert r.held_bytes == idle and r._scratch == 0
    r.close()


def test_a_close_stops_the_ordering_at_its_next_step_and_a_new_one_is_refused(monkeypatch):
    monkeypatch.setattr(store, "ORDER_STEP", 32)
    r = result_of([big_set(1000)])
    v = r.view()
    steps = []
    original = store.Pacer.step

    def step(self, amount=0.0):
        steps.append(1)
        if len(steps) == 30:
            r.close()
        return original(self, amount)

    monkeypatch.setattr(store.Pacer, "step", step)
    with pytest.raises(RunStateError):
        v.order(["POP"])
    count = len(steps)
    assert count <= 31  # the step after the close
    with pytest.raises(RunStateError):
        v.order(["POP"])
    assert r.retained_bytes == 0


def test_a_large_random_column_orders_like_a_plain_sort(monkeypatch):
    monkeypatch.setattr(store, "ORDER_STEP", 128)
    rng = random.Random(4)
    r = result_of([big_set(5000, parts=13, seed=rng.randrange(100))])
    v = r.view()
    for keys in (["POP"], [OrderKey(column=6, descending=True)], ["RATE", "GEO_ID"]):
        assert list(v.order(keys)) == expected(v, keys)
    r.close()
