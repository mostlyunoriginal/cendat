"""The rule for reads during close(), for the reads by position, the bulk
identifiers, the ordering and the export of chosen rows: a bounded read
admitted before close finishes; an iteration stops at its next step; any
read begun after close is refused."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from cendat.contracts import RunStateError
from cendat.engine import export, store

from .test_store import make_set, result_of
from .test_views_reads import big_set

WAIT = 10
BOUNDED = ["set-take", "view-take", "geoids", "geoids-at", "row-ids", "row-ids-at"]


def _reads(result, view):
    table = result[0]
    return {
        "set-take": lambda: table.take([5, 0, 2]),
        "view-take": lambda: view.take([6, 1], columns=["POP", "state"], typed=True),
        "geoids": lambda: table.geoids(1, 5),
        "geoids-at": lambda: table.geoids_at([4, 1]),
        "row-ids": lambda: view.row_ids(),
        "row-ids-at": lambda: view.row_ids_at([3, 3]),
    }


@pytest.mark.parametrize("which", BOUNDED)
def test_a_bounded_read_admitted_before_close_finishes(which, monkeypatch):
    with result_of([make_set()]) as result, ThreadPoolExecutor(max_workers=1) as pool:
        read = _reads(result, result.view())[which]
        expected = read()
        admitted, resume = threading.Event(), threading.Event()
        guard = result._reading

        @contextmanager
        def gated():
            with guard():
                admitted.set()
                assert resume.wait(WAIT)
                yield

        monkeypatch.setattr(result, "_reading", gated)
        future = pool.submit(read)
        future.add_done_callback(lambda _: admitted.set())
        try:
            assert admitted.wait(WAIT) and not future.done()
            result.close()
            assert result.retained_bytes > 0
            with pytest.raises(RunStateError):
                read()
        finally:
            resume.set()
        assert future.result(timeout=WAIT) == expected
        assert result.retained_bytes == 0


@pytest.mark.parametrize("which", BOUNDED + ["order"])
def test_a_read_begun_after_close_is_refused(which):
    result = result_of([make_set()])
    view = result.view()
    reads = _reads(result, view)
    reads["order"] = lambda: view.order(["POP"])
    result.close()
    with pytest.raises(RunStateError):
        reads[which]()


def test_an_ordering_stops_at_its_next_step_after_a_close_from_another_thread(monkeypatch):
    monkeypatch.setattr(store, "ORDER_STEP", 32)
    result = result_of([big_set(600)])
    view = result.view()
    reached, resume = threading.Event(), threading.Event()
    steps = []
    original = store.Pacer.step

    def step(self, amount=0.0):
        steps.append(1)
        if len(steps) == 10:
            reached.set()
            assert resume.wait(WAIT)
        return original(self, amount)

    monkeypatch.setattr(store.Pacer, "step", step)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(view.order, ["POP"])
        try:
            assert reached.wait(WAIT)
            result.close()
        finally:
            resume.set()
        with pytest.raises(RunStateError):
            future.result(timeout=WAIT)
    assert len(steps) == 10  # stopped at the step after the close, before the next pacer step
    assert result.retained_bytes == 0 and result._scratch == 0


@pytest.mark.parametrize("how", ["csv", "records"])
def test_an_export_of_chosen_rows_stops_at_its_next_row_after_close(tmp_path, monkeypatch, how):
    with result_of([make_set()]) as result, ThreadPoolExecutor(max_workers=1) as pool:
        view = result.view()
        path = tmp_path / "output.csv"
        path.write_bytes(b"old")
        original = export._rows
        first, resume = threading.Event(), threading.Event()

        def rows(*args, **kwargs):
            it = original(*args, **kwargs)
            yield next(it)
            first.set()
            assert resume.wait(WAIT)
            yield from it

        monkeypatch.setattr(export, "_rows", rows)
        work = (lambda: view.to_csv(path, rows=[6, 0, 3])) if how == "csv" else (lambda: list(view.to_records(rows=[6, 0, 3])))
        future = pool.submit(work)
        try:
            assert first.wait(WAIT)
            result.close()
        finally:
            resume.set()
        with pytest.raises(RunStateError):
            future.result(timeout=WAIT)
        with pytest.raises(RunStateError):
            view.to_csv(path, rows=[0])
        assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == b"old"
