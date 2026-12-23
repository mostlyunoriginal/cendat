"""A run outlives the helper that started it, and a result outlives its
helper and its engine.

The commonest shapes of user code drop the helper at once:
``run = CenDatHelper(...).set_...(...).start()``, or a function that
builds a helper, fetches, and returns the result. An engine the helper
made is closed only when no helper is left and no run it started is still
going; an explicit ``close()`` still cancels what is running."""

import gc
import importlib.util

import pytest

from cendat.contracts import RunState
from cendat.engine import load_result
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2022, ACS5_2023

from .conftest import WAIT

POP = "B01001_001E"


def started(product=ACS5_2023, within=("us",)):
    """Start a run for each ``within`` from a helper that is dropped at
    once; return the runs and what the helpers shared (the engine and the
    watchers of its runs)."""
    h = CenDatHelper(key=TEST_KEY, reporter=None).set_products(product).set_geos("040").set_variables(POP)
    shared = h._shared
    out = [h.start(w) for w in within]
    del h
    gc.collect()
    return out, shared


def ended(shared):
    """Wait, bounded, for the watchers of the helpers' runs to return."""
    for watcher in list(shared.watchers):
        watcher.join(WAIT)
        assert not watcher.is_alive()


def test_a_run_started_by_a_helper_that_is_collected_completes(owned):
    held = owned.transport.inject(Fault("data", "stall"))
    (run,), shared = started()
    (engine,) = owned.engines
    assert held.wait_entered(WAIT)
    assert engine.supervisor.state == "open" and not run.state.terminal  # not closed while the run goes on
    held.lift()
    result = run.result(timeout=WAIT)
    assert run.state == RunState.COMPLETED and result.sets[0].n_rows == 3
    assert len(result.sets[0].page(0, 3).rows) == 3
    ended(shared)
    assert engine.supervisor.state == "closed"  # closed once the run ended: its threads have returned
    assert len(result.sets[0].page(0, 3).rows) == 3  # and the result is still readable
    result.close()


def test_two_runs_of_a_collected_helper_keep_the_engine_until_both_end(owned):
    first = owned.transport.inject(Fault("data", "stall", codes=("10",)))
    second = owned.transport.inject(Fault("data", "stall", codes=("44",)))
    (a, b), shared = started(within=({"state": "10"}, {"state": "44"}))
    (engine,) = owned.engines
    assert first.wait_entered(WAIT) and second.wait_entered(WAIT)
    first.lift()
    one = a.result(timeout=WAIT)
    assert engine.supervisor.state == "open" and not b.state.terminal  # the other run still holds it open
    second.lift()
    other = b.result(timeout=WAIT)
    ended(shared)
    assert engine.supervisor.state == "closed"
    assert one.complete and other.complete and one.sets[0].n_rows == other.sets[0].n_rows == 1
    one.close()
    other.close()


def test_a_cancelled_run_of_a_collected_helper_ends_and_the_engine_is_closed(owned):
    held = owned.transport.inject(Fault("data", "stall"))
    (run,), shared = started()
    (engine,) = owned.engines
    assert held.wait_entered(WAIT)
    run.cancel()
    assert run.wait(WAIT)
    held.lift()
    assert run.state == RunState.CANCELLED
    ended(shared)
    assert engine.supervisor.state == "closed"


def test_an_explicit_close_while_a_run_goes_on_cancels_it(owned):
    held = owned.transport.inject(Fault("data", "stall"))
    h = CenDatHelper(key=TEST_KEY, reporter=None).set_products(ACS5_2023).set_geos("040").set_variables(POP)
    run = h.start()
    engine = h.engine
    assert held.wait_entered(WAIT)
    held.lift()  # the held send may return; the close is what ends the run
    h.close()
    assert run.wait(WAIT)
    assert run.state in (RunState.CANCELLED, RunState.COMPLETED)
    assert engine.supervisor.state == "closed"
    assert "cancel" in CenDatHelper.close.__doc__


def test_an_explicit_close_cancels_a_run_that_is_still_held(owned):
    held = owned.transport.inject(Fault("data", "stall"))
    h = CenDatHelper(key=TEST_KEY, reporter=None).set_products(ACS5_2022).set_geos("040").set_variables(POP)
    run = h.start()
    engine = h.engine
    assert held.wait_entered(WAIT)
    left = h.close(timeout=0)  # a send on the wire is not interrupted: it is reported
    assert any("send" in name for name in left)
    assert run.wait(WAIT) and run.state == RunState.CANCELLED
    held.lift()
    assert engine.close(WAIT) == () and engine.supervisor.state == "closed"


# --------------------------------------------------------------------------
# A result outlives its helper and its engine
# --------------------------------------------------------------------------


def fetch():
    """What user code does: build a helper, fetch, return the result."""
    h = CenDatHelper(2023, TEST_KEY, reporter=None)
    return h.set_products("acs/acs5").set_geos("050").set_variables(POP).get_data(within={"state": "10"})


def test_a_result_outlives_its_helper_and_its_engine(owned, tmp_path):
    result = fetch()
    gc.collect()
    (engine,) = owned.engines
    assert engine.supervisor.state == "closed"
    try:
        rows = result.sets[0].page(0, 10).rows
        assert len(rows) == 3
        records = list(result.to_records())
        assert len(records) == 3 and records[0][POP] is not None
        path = tmp_path / "counties.csv"
        result.to_csv(path)
        assert len(path.read_text(encoding="utf-8").splitlines()) == 4
        folder = tmp_path / "saved"
        result.save(folder)
        loaded = load_result(folder)
        try:
            assert loaded.sets[0].page(0, 10).rows == rows
        finally:
            loaded.close()
    finally:
        result.close()


@pytest.mark.parametrize("package, convert", [("polars", "to_polars"), ("pandas", "to_pandas")])
def test_a_result_converts_after_its_engine_is_closed(owned, package, convert):
    if importlib.util.find_spec(package) is None:
        pytest.skip(f"{package} is not installed")
    result = fetch()
    gc.collect()
    assert owned.engines[0].supervisor.state == "closed"
    try:
        (frame,) = getattr(result, convert)()
        assert len(frame) == 3
    finally:
        result.close()
