"""What is never done while the permit is held, and never while a lock is.

A step of the permit may hand it to another thread and wait to have it back:
taken under a lock which that thread wants, neither goes on. And a transport's
code, a caller's function and the opening of a file may take any time: no turn
is held across them. Here too: two changes of the limit on sends, and what a
finished run lets go of."""

import gc
import os
import threading
import weakref

import pytest

from cendat.contracts import RunState
from cendat.contracts.transport import HOSTS, SendContext
from cendat.engine import Credential, archive, create_engine, store
from cendat.engine import permit as P
from cendat.engine.clock import VirtualClock
from cendat.testing import (
    TEST_KEY,
    FakeCensusAPI,
    Gate,
    HttpResponse,
    ReferenceEngine,
    Scenario,
    Stall,
    World,
    county_case,
    tract_case,
)
from cendat.testing.http import http_transport
from cendat.testing.world import case_query

from .catalog_support import Caller, until
from .test_http_transport import data

WAIT = 15
GEOID = "0500000US10001"
BODY = b'[["NAME", "state"], ["Rhode Island", "44"]]'


@pytest.fixture
def no_net(monkeypatch):
    """The permit handed over at every step, and no look by itself."""
    monkeypatch.setattr(P, "NET", 3600.0)
    monkeypatch.setattr(P, "SLICE", 0.0)


@pytest.fixture
def geometry():
    case = county_case(geometry=True)
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock())
    result = engine.start(case.query).result(WAIT)
    yield engine, result.sets[0].geometry
    result.close()
    assert engine.close(WAIT) == ()


# --------------------------------------------------------------------------
# Locks
# --------------------------------------------------------------------------


def test_two_readers_of_one_index_do_not_wait_for_each_other(geometry, monkeypatch, no_net):
    """The first builds the index and is made to hand the permit over; the
    second, which gets it, wants the same index."""
    engine, geom = geometry
    permit, blocks = P.permit_of(engine._timers), store.StoredSet._geoid_blocks
    building, first = threading.Event(), []

    def scheduled(self):
        if threading.current_thread() is first[0]:
            building.set()
            assert until(lambda: permit.waiting == 1, WAIT)
        yield from blocks(self)

    monkeypatch.setattr(store.StoredSet, "_geoid_blocks", scheduled)

    def read():
        with engine.turn():
            return geom.rows(GEOID)

    readers = [Caller(read), Caller(read)]
    first.append(readers[0])
    readers[0].start()
    assert building.wait(WAIT)
    readers[1].start()
    assert [r.outcome() for r in readers] == [((0,), None)] * 2
    index = geom._row_index
    assert index is not None and geom.rows("nowhere") == () and geom._row_index is index


def test_a_step_under_one_of_the_engines_locks_is_refused(geometry, monkeypatch):
    """The check the engine's tests run with: it knows the locks the engine
    makes, and refuses a step, a turn and a taking back under one."""
    engine, geom = geometry
    permit = P.Permit()
    P.step()
    with geom._index_lock:
        with pytest.raises(AssertionError, match="lock"):
            P.step()
        with pytest.raises(AssertionError, match="lock"):
            with permit.turn():
                pass
    with permit.turn() as turn:
        with geom._index_lock:
            with pytest.raises(AssertionError, match="lock"):
                turn.step()
            with pytest.raises(AssertionError, match="lock"):
                with P.aside():
                    pass
        with P.aside():
            pass
        assert P.held()
    from .conftest import STEPPED_UNDER

    assert len(STEPPED_UNDER) == 4 and all("store.py" in where for _, where, _ in STEPPED_UNDER)
    STEPPED_UNDER.clear()  # each was made here on purpose


# --------------------------------------------------------------------------
# Code that is not the engine's
# --------------------------------------------------------------------------


@pytest.fixture
def over_http():
    clock = VirtualClock()
    transport, _ = http_transport(lambda request: HttpResponse(200, (), BODY), clock=clock)
    engine = create_engine(Credential(TEST_KEY), clock=clock, transport=transport)
    engine.check_credential()  # its host is known
    yield engine, transport
    assert engine.close(WAIT) == ()
    transport.close()


def test_a_change_of_the_limit_puts_the_callers_turn_down_before_a_transport_is_called(over_http):
    engine, transport = over_http
    seen = []
    transport.on_throttle(lambda *change: seen.append((change, P.held())))
    with engine.turn() as turn:
        engine.set_sends_limit(4)
        turn.step()
        assert P.held()
    assert seen == [((HOSTS[0], 4, "throttled"), False)]


def _limits(engine, transport):
    return engine.sends_limit, *(transport.throttle(h).limit for h in HOSTS)


@pytest.mark.parametrize("first,second", [(7, 2), (3, 9)])
def test_two_changes_of_the_limit_are_made_one_after_the_other(over_http, monkeypatch, first, second):
    engine, transport = over_http
    change, reached, go = engine.supervisor.set_send_limit, threading.Event(), threading.Event()

    def held(limit):
        if limit == first:
            reached.set()
            assert go.wait(WAIT)
        return change(limit)

    monkeypatch.setattr(engine.supervisor, "set_send_limit", held)
    one = Caller(engine.set_sends_limit, first)
    one.start()
    assert reached.wait(WAIT)
    two = Caller(engine.set_sends_limit, second)
    two.start()
    two.join(0.05)  # nothing depends on how far it comes
    go.set()
    assert one.outcome()[1] is None and two.outcome()[1] is None
    assert _limits(engine, transport) == (second,) * 3


def test_a_change_made_by_a_callback_of_a_change_stands(over_http):
    engine, transport = over_http
    transport.on_throttle(lambda host, limit, why: engine.set_sends_limit(5) if limit == 7 else None)
    engine.set_sends_limit(7)
    assert _limits(engine, transport) == (5,) * 3


def test_the_keys_a_reply_is_searched_for_are_read_before_its_turn(monkeypatch):
    transport, _ = http_transport(lambda request: HttpResponse(200, (), BODY), clock=VirtualClock())
    permit, seen = P.Permit(), []

    def held():
        seen.append(P.held())
        return ()

    assert transport.send(data(), SendContext(held=held, decoding=P.Decoding(permit, None))).outcome == "table"
    transport.close()
    assert seen and not any(seen)


def test_a_run_reads_its_keys_outside_its_turns(monkeypatch):
    from cendat.engine.resolve import _Context

    clock = VirtualClock()
    transport, _ = http_transport(FakeCensusAPI(World()), clock=clock)
    engine = create_engine(Credential(TEST_KEY), clock=clock, transport=transport)
    keys, seen = _Context.keys, []

    def read(self):
        seen.append((threading.current_thread().name.startswith("cendat-send"), P.held()))
        return keys(self)

    monkeypatch.setattr(_Context, "keys", read)
    run = engine.start(case_query("counties"))
    assert run.wait(WAIT) and run.state == RunState.COMPLETED
    assert engine.close(WAIT) == ()
    assert (True, False) in seen and (True, True) not in seen


def test_no_file_is_opened_in_a_turn(tmp_path, monkeypatch):
    case = county_case({"10": ["001"]})
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock())
    result = engine.start(case.query).result(WAIT)
    result.save(tmp_path / "saved")
    result.close()
    seen, fdopen = [], os.fdopen

    def opened(*args, **kw):
        seen.append(P.held())
        return fdopen(*args, **kw)

    monkeypatch.setattr(os, "fdopen", opened)
    with engine.turn():
        archive.load_result(tmp_path / "saved").close()
        assert P.held()
    monkeypatch.undo()
    assert seen and not any(seen) and engine.close(WAIT) == ()


# --------------------------------------------------------------------------
# A finished run
# --------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["completed", "with a listing and a callback", "cancelled"])
def test_the_handle_of_a_finished_run_does_not_keep_its_key(how):
    case, gate = tract_case() if "listing" in how else county_case(), None
    if how == "cancelled":
        gate = Gate("held")
        case.on("data", Stall(gate))
    key = Credential(TEST_KEY)
    ref = weakref.ref(key)
    engine = ReferenceEngine(Scenario(case), key, clock=VirtualClock())
    del key
    run = engine.start(case.query, on_event=(lambda event: None) if "callback" in how else None)
    if gate is not None:
        assert gate.wait_entered(WAIT)
        run.cancel()
        gate.release()
    assert run.wait(WAIT)
    run.result().close()
    engine.set_credential(None)
    assert engine.close(WAIT) == ()
    del engine, case, gate
    gc.collect()
    assert ref() is None and run.state.terminal
    # Neither end of the chain that led to it is kept: the hook, and whom to tell.
    assert run._core.dispatcher._before_last is None


def test_a_requester_that_left_has_nobody_to_tell():
    from cendat.engine.supervisor import Supervisor

    requester = Supervisor(1).grants.requester("r", tell=lambda cls, **fields: None)
    requester.leave()
    assert requester.tell is None
