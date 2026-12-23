"""The helper asks its engine which threads are the engine's own and which
texts hold a key it holds; it keeps no rule of its own for either.

A helper closed from one of its engine's threads (an event callback) hands
the engine's close to a thread of its own, since ``close()`` waits for the
engine's threads; closed from any other thread, a thread another engine
started or a thread of the caller's whatever its name, it closes the engine
there and then."""

import threading

import pytest

from cendat.contracts import QueryError, RunFinished
from cendat.engine import Credential
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY
from cendat.testing.world import ACS5_2023

from .conftest import WAIT

POP = "B01001_001E"


def ready(h):
    return h.set_products(ACS5_2023).set_geos("040").set_variables(POP)


def close_on(thread_target, name):
    """Run ``thread_target`` on a new thread named ``name`` and wait for it."""
    thread = threading.Thread(target=thread_target, name=name)
    thread.start()
    thread.join(WAIT)
    assert not thread.is_alive(), "the closing thread did not finish"


# --------------------------------------------------------------------------
# Which threads are the engine's
# --------------------------------------------------------------------------


def test_a_callback_on_the_engines_delivery_thread_hands_the_close_to_another_thread(owned):
    h = ready(CenDatHelper(key=TEST_KEY, reporter=None))
    shared, engine = h._shared, h.engine
    done = threading.Event()
    seen = {}

    def on_event(event):
        if isinstance(event, RunFinished):
            seen["left"] = h.close()
            done.set()

    run = h.start(on_event=on_event)
    assert done.wait(WAIT)
    assert seen["left"] == ()
    closer = shared.closer
    assert closer is not None and closer.name == "cendat-helper-close"
    closer.join(WAIT)
    assert not closer.is_alive() and shared.left == () and engine.supervisor.state == "closed"
    run.result(timeout=WAIT).close()


def test_a_thread_of_a_second_engine_closes_the_first_helpers_engine_in_place(owned):
    first = ready(CenDatHelper(key=TEST_KEY, reporter=None))
    second = ready(CenDatHelper(key=TEST_KEY, reporter=None))
    shared, engine, other = first._shared, first.engine, second.engine
    assert engine is not other
    done = threading.Event()
    seen = {}

    def on_event(event):
        if isinstance(event, RunFinished):
            seen["thread"] = threading.current_thread().name
            seen["left"] = first.close()
            seen["state"] = engine.supervisor.state
            done.set()

    run = second.start(on_event=on_event)
    assert done.wait(WAIT)
    assert seen["thread"].startswith("cendat-events-")  # a delivery thread of the second engine
    assert seen["left"] == () and seen["state"] == "closed"
    assert shared.closer is None  # closed there and then, not handed on
    run.result(timeout=WAIT).close()
    second.close()


def test_a_users_thread_named_like_the_engines_closes_the_engine_in_place(owned):
    h = ready(CenDatHelper(key=TEST_KEY, reporter=None))
    shared, engine = h._shared, h.engine
    seen = {}

    def close():
        seen["left"] = h.close()
        seen["state"] = engine.supervisor.state

    close_on(close, "cendat-mine")
    assert seen == {"left": (), "state": "closed"}
    assert shared.closer is None


def test_the_helper_goes_by_the_engines_answer(owned):
    h = CenDatHelper(key=TEST_KEY, reporter=None)
    shared, engine = h._shared, h.engine
    engine.owns_thread = lambda thread=None: True  # the engine says the calling thread is its own
    try:
        assert h.close() == ()
        closer = shared.closer
        assert closer is not None
        closer.join(WAIT)
        assert engine.supervisor.state == "closed"
    finally:
        del engine.owns_thread


def test_an_engine_whose_answer_raises_is_closed_from_a_thread_of_the_helpers(owned):
    h = CenDatHelper(key=TEST_KEY, reporter=None)
    shared, engine = h._shared, h.engine

    def broken(thread=None):
        raise RuntimeError("cannot say")

    engine.owns_thread = broken
    try:
        assert h.close() == ()
        assert shared.closer is not None
        shared.closer.join(WAIT)
        assert engine.supervisor.state == "closed"
    finally:
        del engine.owns_thread


# --------------------------------------------------------------------------
# Which texts hold a key
# --------------------------------------------------------------------------


def test_a_value_the_engine_says_holds_its_key_is_refused(owned):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        engine = h.engine
        h.set_products(ACS5_2023)
        engine.holds_key = lambda text: text == POP
        try:
            with pytest.raises(QueryError) as caught:
                h.set_variables(POP)
            assert caught.value.codes == ("query.contains_key",)
            assert POP not in str(caught.value)
            h.dismiss_failed_edit()
            h.set_variables("B01001_002E")
        finally:
            del engine.holds_key


def test_a_key_set_on_an_engine_passed_in_is_refused_as_a_value(owned):
    engine = owned.engine()
    with CenDatHelper(2023, engine=engine, reporter=None) as h:
        engine.set_credential(Credential(TEST_KEY))
        h.set_products(ACS5_2023)
        with pytest.raises(QueryError) as caught:
            h.set_variables(TEST_KEY)
        assert caught.value.codes == ("query.contains_key",)
        assert TEST_KEY not in str(caught.value)


def test_a_helper_with_no_engine_yet_checks_its_own_key_only(owned):
    h = CenDatHelper(2023, TEST_KEY, reporter=None)
    try:
        shared = h._shared
        assert shared._engine is None  # not made yet
        assert shared.holds_key(TEST_KEY) is True and shared.holds_key(POP) is False
        assert shared._engine is None  # asking made no engine
    finally:
        h.close()
