"""Who owns the engine, who shares it, and when it is closed; and the
copies a helper refuses."""

import copy
import gc
import pickle
import threading
import weakref

import pytest

from cendat.contracts import CredentialError, RunFinished, RunStateError
from cendat.engine import Credential
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2022, ACS5_2023, LISTED

from .conftest import WAIT

POP = "B01001_001E"
OTHER_KEY = "fedcba9876543210fedcba9876543210"


def ready(h, product=ACS5_2023):
    return h.set_products(product).set_geos("040").set_variables(POP)


# --------------------------------------------------------------------------
# The constructor
# --------------------------------------------------------------------------


def test_years_and_key_are_positional_and_engine_and_reporter_keyword_only(owned):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        assert h.years == (2023,)
    with CenDatHelper(range(2021, 2024), reporter=None) as h:
        assert h.years == (2021, 2022, 2023)
    with pytest.raises(TypeError):
        CenDatHelper(2023, TEST_KEY, owned.engine())


def test_the_engine_is_made_on_first_need_and_owned(owned):
    h = CenDatHelper(key=TEST_KEY, reporter=None)
    assert owned.engines == []  # nothing made yet
    h.list_products()
    (engine,) = owned.engines
    assert h.engine is engine and engine.supervisor.state == "open"
    assert h.close() == ()
    assert engine.supervisor.state == "closed"  # every activity ended, every thread returned


def test_leaving_the_with_block_closes_an_owned_engine_even_after_an_error(owned):
    with pytest.raises(ZeroDivisionError):
        with CenDatHelper(key=TEST_KEY, reporter=None) as h:
            engine = h.engine
            1 / 0
    assert engine.supervisor.state == "closed" and h.closed


def test_close_twice_is_harmless(owned):
    h = CenDatHelper(reporter=None)
    engine = h.engine
    assert h.close() == () and h.close() == ()
    assert engine.supervisor.state == "closed"


def test_an_engine_passed_in_is_never_closed_and_gets_the_key(fake, key):
    engine = fake.engine()
    h = CenDatHelper(key=TEST_KEY, engine=engine, reporter=None)
    assert h.engine is engine
    result = ready(h).get_data()  # the engine was given the helper's key
    result.close()
    h.close()
    assert engine.supervisor.state == "open"
    ref = weakref.ref(CenDatHelper(engine=engine, reporter=None))
    gc.collect()
    assert ref() is None and engine.supervisor.state == "open"


def test_after_close_every_method_that_needs_the_engine_raises_a_clear_error(owned):
    h = ready(CenDatHelper(key=TEST_KEY, reporter=None))
    h.close()
    for call in (lambda: h.engine, h.list_products, h.get_data, h.plan, h.start, h.clone, lambda: h.load_key(TEST_KEY),
                 h.clear_key, lambda: h.set_geos("050"), lambda: h.products):
        with pytest.raises(RunStateError) as caught:
            call()
        assert caught.value.codes == ("run.bad_state",) and "closed" in str(caught.value)
    assert h.query().targets  # what needs no engine still answers


# --------------------------------------------------------------------------
# Clones share the engine
# --------------------------------------------------------------------------


def test_a_clone_has_the_same_selection_its_own_failed_edits_and_the_same_engine(owned):
    h = ready(CenDatHelper(key=TEST_KEY, reporter=None))
    c = h.clone()
    assert c.selection == h.selection and c.engine is h.engine
    with pytest.raises(Exception):
        c.set_variables("nope")
    assert h.query()  # the clone's failure is its own
    c.close()
    h.close()


def test_clones_share_one_limit_on_requests_in_flight(owned):
    h = ready(CenDatHelper(key=TEST_KEY, reporter=None))
    c = ready(h.clone(), ACS5_2022)
    held_a = owned.transport.inject(Fault("data", "stall", product=ACS5_2023))
    held_b = owned.transport.inject(Fault("data", "stall", product=ACS5_2022))
    runs = [h.start(), c.start()]
    assert held_a.wait_entered(WAIT) and held_b.wait_entered(WAIT)
    engine = h.engine
    assert c.engine is engine and len(owned.engines) == 1
    assert engine.sends_in_flight == 2 and engine.sends_limit == 32  # one count, one limit, for both
    held_a.lift()
    held_b.lift()
    for run in runs:
        run.result(timeout=WAIT).close()
    c.close()
    h.close()


def test_the_engine_is_closed_when_the_last_sharing_helper_is_closed(owned):
    h = CenDatHelper(key=TEST_KEY, reporter=None)
    c = h.clone()
    engine = h.engine
    h.close()
    assert engine.supervisor.state == "open"
    ready(c).get_data().close()  # the clone still works
    c.close()
    assert engine.supervisor.state == "closed"


def test_load_key_and_clear_key_act_on_the_engine_shared_with_clones(owned):
    h = CenDatHelper(key=TEST_KEY, reporter=None).set_products(LISTED).set_geos("140").set_variables(POP)
    c = h.clone()
    c.clear_key()
    with pytest.raises(CredentialError):
        h.plan(within={"state": "10"})
    c.load_key(TEST_KEY)
    assert h.plan(within={"state": "10"}).summary().data_requests == 3
    assert "clones" in CenDatHelper.load_key.__doc__ and "clones" in CenDatHelper.clear_key.__doc__
    c.close()
    h.close()


def test_a_key_that_is_empty_or_malformed_is_refused(owned):
    with CenDatHelper(reporter=None) as h:
        for bad in ("", None, "short", "x" * 40 + "!"):
            with pytest.raises(CredentialError):
                h.load_key(bad)
        h.load_key(Credential(TEST_KEY))
    with pytest.raises(CredentialError):
        CenDatHelper(key="", reporter=None)


# --------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------


def test_an_owned_engine_is_closed_when_the_last_helper_is_collected(owned):
    h = CenDatHelper(key=TEST_KEY, reporter=None)
    c = h.clone()
    engine = h.engine
    ref = weakref.ref(h)
    del h
    gc.collect()
    assert ref() is None and engine.supervisor.state == "open"  # the clone keeps it
    ref = weakref.ref(c)
    del c
    gc.collect()
    assert ref() is None and engine.supervisor.state == "closed"


def test_a_helper_collected_on_an_engine_thread_has_its_engine_closed_from_another_thread(owned):
    h = ready(CenDatHelper(key=TEST_KEY, reporter=None))
    shared = h._shared
    engine = h.engine
    held = owned.transport.inject(Fault("data", "stall"))
    box = [h]
    dropped = threading.Event()
    where = []

    def on_event(event):
        if isinstance(event, RunFinished):
            where.append(threading.current_thread().name)
            box.clear()  # the last reference goes here, on the engine's delivery thread
            dropped.set()

    # A run the engine starts for the caller directly: the helper does not
    # keep the engine open for it, so the helper's going closes the engine.
    run = engine.start(h.query(), on_event=on_event)
    del h
    assert held.wait_entered(WAIT)
    held.lift()
    run.result(timeout=WAIT).close()
    assert dropped.wait(WAIT)
    assert where[0].startswith("cendat-events-")
    closer = shared.closer
    assert closer is not None and closer.name == "cendat-helper-close"
    closer.join(WAIT)
    assert not closer.is_alive() and shared.left == () and engine.supervisor.state == "closed"


# --------------------------------------------------------------------------
# Copies
# --------------------------------------------------------------------------


@pytest.mark.parametrize("make", [pickle.dumps, copy.deepcopy, copy.copy], ids=["pickle", "deepcopy", "copy"])
def test_a_helper_cannot_be_pickled_or_copied_and_the_error_names_clone_and_saving_the_query(owned, make):
    with CenDatHelper(key=TEST_KEY, reporter=None) as h:
        with pytest.raises(TypeError) as caught:
            make(h)
        assert "clone()" in str(caught.value) and "save" in str(caught.value)
