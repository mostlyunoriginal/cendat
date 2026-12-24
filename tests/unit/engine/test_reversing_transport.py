"""The test kit's transports that deliver in reverse, and what they ask of the
virtual clock."""

import pytest

from cendat.contracts import RunSettings, RunState
from cendat.engine import Credential
from cendat.engine import attempts as A
from cendat.engine.clock import VirtualClock
from cendat.engine.supervisor import Supervisor
from cendat.engine.work import _Internal
from cendat.testing import TEST_KEY, ReferenceEngine, ReversingScenarioTransport, ReversingTransport, Scenario, WorldHarness

from .window_kit import WAIT, counties

#: Its runs have the widths they ask for, whatever width the suite is run at.
OWN_WIDTH = True


@pytest.mark.parametrize("width, order", [(1, [1, 2, 3, 4, 5]), (2, [1, 3, 4, 5, 2]), (4, [1, 5, 4, 3, 2])])
def test_the_newest_reply_comes_first_once_nothing_else_can_happen(width, order):
    clock = VirtualClock()
    transport = ReversingScenarioTransport(clock=clock)
    case = counties(5)
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=clock, transport=transport) as engine:
        assert engine.start(case.query, settings=RunSettings(max_workers=width)).result(timeout=WAIT).complete
    assert transport.delivered == [f"w00000{k}" for k in order] and transport.most == min(width, 4)


def test_the_fake_services_replies_come_in_reverse_and_a_barrier_still_holds():
    h = WorldHarness(transport=ReversingTransport)
    try:
        held = h.barrier("submitted", "data", skip=1, times=1)
        run = h.engine.start(h.query("tracts"), settings=RunSettings(max_workers=3))
        assert held.wait_entered(WAIT)
        assert not run.wait(0.05)
        held.lift()
        assert run.result(timeout=WAIT).complete and h.transport.most > 1
    finally:
        h.close()


def test_a_cancelled_send_is_dropped_without_waiting_for_its_turn():
    h = WorldHarness(transport=ReversingTransport)
    try:
        held = h.barrier("submitted", "data", skip=1, times=1)
        run = h.engine.start(h.query("tracts"), settings=RunSettings(max_workers=2))
        assert held.wait_entered(WAIT)
        run.cancel()
        assert run.wait(WAIT) and run.state == RunState.CANCELLED
        run.result().close()
    finally:
        h.close()


def test_it_needs_a_clock_that_knows_its_owners():
    with pytest.raises(ValueError, match="virtual clock"):
        ReversingScenarioTransport(clock=None)


def test_a_clock_is_idle_once_its_owners_wait_for_so_many_attempts():
    clock = VirtualClock()
    timers = Supervisor(1).timers(clock)
    assert clock.idle(0) and not clock.idle(1)
    me = timers.join("an owner")
    me.bind()
    assert not clock.idle(0)  # it runs
    flag = []
    with timers.parked(lambda: bool(flag), "something"):
        assert clock.idle(0) and not clock.idle(1)
        out = me.issue()
        assert clock.idle(1) and not clock.idle(0)
        flag.append(True)
        assert not clock.idle(1)  # it has something to do
        out.given_up()
    me.leave()


def test_a_request_is_waited_for_alone_only_by_an_owner_with_nothing_else_out():
    class Busy:
        busy = True

    class Context:
        _mailbox = Busy()

    with pytest.raises(_Internal, match="others out"):
        A.send(Context(), A.Sending(None, "metadata", 0, (), None))
