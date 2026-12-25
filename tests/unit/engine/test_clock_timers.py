"""The timer queue, and who may let a virtual clock move: one rule at a time.

Every wait here is for a state the test can observe, with its own time limit,
and says who held the clock back when it runs out."""

import math
import threading
import weakref

import pytest

from cendat.engine import CancelToken
from cendat.engine import clock as clock_module
from cendat.engine import inflight
from cendat.engine.clock import Clock, Timers, VirtualClock
from cendat.engine.supervisor import Supervisor

WAIT = 15


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    """The periodic look of a wait an hour away: what completes here was
    woken by its change."""
    monkeypatch.setattr(Timers, "NET", 3600.0)


class Waiter:
    """A thread that waits ``seconds`` on ``timers`` and notes when it woke.
    It joins the register before it is started, as an engine's owners do."""

    def __init__(self, timers, seconds, cancel=None, name="waiter"):
        self.timers, self.woke, self.cancelled = timers, None, None
        self.me = timers.join(name)

        def body():
            self.me.bind()
            try:
                self.cancelled = timers.wait(seconds, cancel)
                self.woke = timers.clock.monotonic()
            finally:
                self.me.leave()

        self.thread = threading.Thread(target=body, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def join(self):
        self.thread.join(WAIT)
        assert not self.thread.is_alive(), getattr(self.timers.clock, "held_back", lambda: "")()


def _parked(clock, n):
    """Wait until ``n`` participants are parked and nobody else moves time."""
    seen = threading.Event()
    for _ in range(int(WAIT / 0.01)):
        with clock._cond:
            if sum(p.state == "parked" and not p.stirred() for p in clock._register) == n:
                return
        seen.wait(0.01)
    raise AssertionError(clock.held_back())


def _ended(supervisor):
    return supervisor.wait_until(lambda state, acts: not acts, WAIT)


def test_two_waits_asked_together_end_at_the_later_not_at_their_sum():
    clock, s = VirtualClock(), Supervisor(1)
    timers = s.timers(clock)
    a, b = Waiter(timers, 2.0), Waiter(timers, 7.0)
    a.start(), b.start()
    a.join(), b.join()
    assert (a.woke, b.woke, clock.monotonic()) == (2.0, 7.0, 7.0) and sorted(clock.slept) == [2.0, 7.0]


def test_waits_on_two_registers_share_the_clocks_one_decision():
    clock = VirtualClock()
    a, b = Waiter(Supervisor(1).timers(clock), 2.0), Waiter(Supervisor(1).timers(clock), 7.0)
    a.start(), b.start()
    a.join(), b.join()
    assert (a.woke, b.woke) == (2.0, 7.0)


def test_a_running_participant_holds_time_back_until_it_leaves():
    clock, s = VirtualClock(), Supervisor(1)
    timers = s.timers(clock)
    busy = timers.join("busy")
    waiter = Waiter(timers, 5.0).start()
    _parked(clock, 1)
    assert clock.monotonic() == 0.0 and "busy: running, 0 out (holds time back)" in clock.held_back()
    busy.leave()
    busy.leave()  # safe to repeat
    waiter.join()
    assert waiter.woke == 5.0


def test_the_earliest_wait_cancelled_is_not_moved_to():
    clock, s = VirtualClock(), Supervisor(1)
    timers, token = s.timers(clock), CancelToken()
    busy = timers.join("busy")
    first, second = Waiter(timers, 2.0, token).start(), Waiter(timers, 7.0).start()
    _parked(clock, 2)
    token.cancel()
    first.join()
    assert first.cancelled is True and first.woke == 0.0
    busy.leave()
    second.join()
    assert second.woke == 7.0


def test_a_parked_participant_whose_token_is_cancelled_holds_time_back_before_it_wakes():
    clock, s = VirtualClock(), Supervisor(1)
    timers, token = s.timers(clock), CancelToken()
    me = timers.join("me")
    me.bind()
    timers.arm(3.0, threading.Event(), participant=me)
    token.cancel_deferred()  # the flag alone: nothing has woken the owner yet
    with timers.parked(lambda: token.cancelled, "a cancel"):
        assert clock.monotonic() == 0.0
    me.leave()


def test_an_attempt_out_counts_until_it_is_taken_and_its_thread_has_ended():
    clock, s = VirtualClock(), Supervisor(1)
    timers = s.timers(clock)
    owner = timers.join("owner")
    out = owner.issue()
    waiter = Waiter(timers, 4.0).start()
    owner.bind()
    with timers.parked(lambda: False, "an outcome"):
        _parked(clock, 2)
        assert clock.monotonic() == 0.0
        out.taken()
        assert clock.monotonic() == 0.0, "the place was not given back yet"
        out.ended()
        waiter.join()
    assert waiter.woke == 4.0
    out.given_up()  # settled already: counted once
    assert owner.out == 0
    owner.leave()


def test_an_attempt_given_up_no_longer_counts():
    clock, s = VirtualClock(), Supervisor(1)
    timers = s.timers(clock)
    owner = timers.join("owner")
    out = owner.issue()
    owner.leave()
    waiter = Waiter(timers, 4.0).start()
    _parked(clock, 1)
    assert clock.monotonic() == 0.0  # its owner has left; the attempt is still out
    out.given_up()
    waiter.join()
    out.ended()
    assert waiter.woke == 4.0 and owner.out == 0


def test_an_advance_moves_the_clock_whoever_is_running_and_wakes_all_that_is_due():
    clock, s = VirtualClock(), Supervisor(1)
    timers = s.timers(clock)
    busy = timers.join("busy")
    a, b, c = (Waiter(timers, x).start() for x in (2.0, 7.0, 30.0))
    _parked(clock, 3)
    clock.advance(10.0)
    a.join(), b.join()
    assert a.woke == b.woke == 10.0 and c.woke is None
    busy.leave()
    c.join()
    assert c.woke == 30.0


def test_an_owner_whose_time_has_come_is_counted_before_it_is_woken():
    """The clock moves for one owner; before that owner's event is set, the
    last other one stops. Nobody is left who runs, yet the clock stays."""
    clock = VirtualClock()
    timers = Supervisor(1).timers(clock)
    first, last, other = timers.join("first"), timers.join("last"), timers.join("other")
    seen = []

    class Late(threading.Event):
        def set(self):
            last.leave()
            seen.append(clock.monotonic())
            super().set()

    wake = Late()
    timers.arm(2.0, wake, participant=first)
    timers.arm(7.0, threading.Event(), participant=other)
    for me in (first, other):
        clock._park(me, lambda: False, "a time")
    clock.advance(2.0)
    assert seen == [2.0] and first.state == "running", clock.held_back()
    for me in (first, other):
        me.leave()


@pytest.mark.parametrize("how", ["a mailbox", "a plain wait"])
def test_a_time_that_comes_between_an_owners_last_look_and_its_park_is_not_parked_past(monkeypatch, how):
    """A test moves the clock: the owner's entry is marked due, its event is
    not set yet, and the owner, which looked just before, parks. Someone
    else's later time must not be moved to."""
    clock = VirtualClock()
    timers = Supervisor(1).timers(clock)
    looked, marked, set_now, parked = (threading.Event() for _ in range(4))
    real_park, real_set = clock._park, clock_module._set
    outcome = []

    def park(participant, *rest):
        if participant.name == "owner" and not looked.is_set():
            looked.set()
            assert marked.wait(WAIT)
        real_park(participant, *rest)
        if participant.name == "owner":
            parked.set()

    def late_set(wakes):
        if threading.current_thread().name == "the mover":
            marked.set()
            assert set_now.wait(WAIT)
        real_set(wakes)

    monkeypatch.setattr(clock, "_park", park)
    monkeypatch.setattr(clock_module, "_set", late_set)
    me = timers.join("owner")  # running from here: the other's time waits
    other = Waiter(timers, 7.0, name="other").start()
    _parked(clock, 1)

    def body():
        me.bind()
        try:
            if how == "a mailbox":
                with inflight.Mailbox(timers, CancelToken(), "owner") as box:
                    box.later("the wait", 2.0)
                    outcome.append((box.next(), clock.monotonic()))
            else:
                outcome.append((timers.wait(2.0, CancelToken()), clock.monotonic()))
        finally:
            me.leave()

    owner = threading.Thread(target=body, daemon=True)
    mover = threading.Thread(target=clock.advance, args=(2.0,), name="the mover", daemon=True)
    try:
        owner.start()
        assert looked.wait(WAIT), clock.held_back()
        mover.start()
        assert parked.wait(WAIT), clock.held_back()
        assert clock.monotonic() == 2.0 and other.woke is None, clock.held_back()
    finally:
        marked.set()
        set_now.set()
    owner.join(WAIT)
    assert outcome == [(("due", "the wait") if how == "a mailbox" else False, 2.0)], clock.held_back()
    other.join()
    assert other.woke == 7.0


def test_a_wait_of_no_time_ends_at_once_though_time_is_held_back():
    clock = VirtualClock()
    timers = Supervisor(1).timers(clock)
    busy = timers.join("busy")
    waiter = Waiter(timers, 0.0).start()
    waiter.join()
    assert waiter.cancelled is False and clock.slept == [0.0]
    busy.leave()


def test_what_is_due_together_becomes_due_in_a_stable_order():
    clock = VirtualClock()
    timers = Timers(clock, None)
    order = []

    class Noted(threading.Event):
        def __init__(self, name):
            super().__init__()
            self.name = name

        def set(self):
            order.append(self.name)
            super().set()

    timers.arm(5.0, Noted("deadline at 5"), after=True)
    for name in ("first at 5", "second at 5"):
        timers.arm(5.0, Noted(name))
    timers.arm(3.0, Noted("at 3"))
    clock.advance(6.0)
    assert order == ["at 3", "first at 5", "second at 5", "deadline at 5"]


def test_a_deadline_is_due_at_the_first_instant_after_it():
    clock = VirtualClock()
    timers = Timers(clock, None)
    wake = threading.Event()
    entry = timers.arm(5.0, wake, after=True)
    clock.advance(5.0)
    assert entry.state == "armed" and not wake.is_set()
    clock.advance(math.ulp(5.0))
    assert entry.state == "due" and wake.is_set()


def test_a_clock_that_moves_itself_to_a_deadline_goes_just_past_it():
    clock = VirtualClock()
    timers = Timers(clock, None)
    wake = threading.Event()
    with timers.joined("owner") as me:
        timers.arm(5.0, wake, after=True, participant=me)
        with timers.parked(wake.is_set, "a deadline"):
            assert wake.wait(WAIT), clock.held_back()
    assert clock.monotonic() == math.nextafter(5.0, math.inf)


def test_a_wait_already_cancelled_is_neither_registered_nor_told():
    clock, token = VirtualClock(), CancelToken()
    token.cancel()
    assert Timers(clock, None).wait(5.0, token) is True
    assert clock.slept == [] and clock.monotonic() == 0.0


@pytest.mark.parametrize("make_clock", [Clock, VirtualClock])
def test_the_timers_thread_ends_at_the_close_with_entries_armed(make_clock):
    clock, s = make_clock(), Supervisor(1)
    timers = s.timers(clock)
    wake = threading.Event()
    entry = timers.arm(clock.monotonic() + 3600.0, wake)
    assert s.wait_until(lambda state, acts: [a.state for a in acts if a.kind == "timer"] == ["running"], WAIT)
    s.begin_close()
    assert _ended(s) and not timers.running and timers.entries() == ()
    assert entry.state == "dropped" and not wake.is_set()
    assert timers.arm(0.0, wake).state == "dropped" and not wake.is_set()
    assert s.wait_until(lambda state, acts: state == "closed", WAIT)


@pytest.mark.parametrize("make_clock", [Clock, VirtualClock])
def test_the_timers_thread_ends_once_nothing_has_been_armed_for_a_while(make_clock):
    clock, s = make_clock(), Supervisor(1)
    timers = s.timers(clock)
    entry = timers.arm(clock.monotonic() + 3600.0, threading.Event())
    assert s.wait_until(lambda state, acts: timers._asleep == "entry", WAIT)
    entry.drop()  # wakes the thread, which was asleep for an hour
    assert _ended(s) and not timers.running


@pytest.mark.parametrize("make_clock", [Clock, VirtualClock])
@pytest.mark.parametrize("asleep", ["entry", "idle"])
def test_the_sleeping_thread_keeps_nothing_of_a_dropped_entry(make_clock, asleep):
    """What an entry was for (a send, its work, its rows) must not live on
    until the thread next wakes."""
    class Item:
        pass

    clock, s = make_clock(), Supervisor(1)
    timers = s.timers(clock)
    timers.IDLE = 3600.0
    try:
        due = clock.monotonic() + (7200.0 if asleep == "entry" else 0.0)
        keeper = timers.arm(clock.monotonic() + 9000.0, threading.Event())
        assert s.wait_until(lambda state, acts: timers._asleep == "entry", WAIT)
        if asleep == "idle":
            keeper.drop()
            assert s.wait_until(lambda state, acts: timers._asleep == "idle", WAIT)
            due = clock.monotonic() + 9000.0
        item = Item()
        ref = weakref.ref(item)
        entry = timers.arm(due, threading.Event(), item=item)
        assert s.wait_until(lambda state, acts: timers._asleep == asleep, WAIT)
        del item
        entry.drop()
        assert ref() is None
    finally:
        timers.close()
    assert _ended(s)


def test_one_deadline_after_another_does_not_keep_the_thread_awake():
    """A drop that empties the queue wakes the thread once; it then idles,
    whatever is armed far ahead meanwhile, and a nearer time still wakes it."""
    s = Supervisor(1)
    timers = s.timers(Clock())
    timers.IDLE = 1800.0
    far = timers.arm(Clock().monotonic() + 3600.0, threading.Event())
    assert s.wait_until(lambda state, acts: timers._asleep == "entry", WAIT)
    far.drop()
    timers.arm(Clock().monotonic() + 3600.0, threading.Event())
    assert s.wait_until(lambda state, acts: timers._asleep == "idle", WAIT)
    wake = threading.Event()
    timers.arm(Clock().monotonic(), wake)
    assert wake.wait(WAIT)
    timers.close()
    assert _ended(s)


@pytest.mark.parametrize("what", ["a backoff", "a send's deadline"])
def test_on_the_real_clock_the_timers_thread_delivers(monkeypatch, what):
    """Only the timer thread sees time pass until it delivers. Neither
    the owner nor a late-starting send can decide the deadline first."""
    monkeypatch.setattr(inflight, "_RECHECK", 3600.0)
    delivered, by, real_set = threading.Event(), [], clock_module._set

    class Stopped(Clock):
        start = Clock().monotonic()

        def monotonic(self):
            if threading.current_thread().name != Timers.NAME and not delivered.is_set():
                return self.start
            return super().monotonic()

    def noted(wakes):
        if wakes:
            by.append(threading.current_thread().name)
            delivered.set()
        real_set(wakes)

    monkeypatch.setattr(clock_module, "_set", noted)
    clock, s, token, gate = Stopped(), Supervisor(1), CancelToken(), threading.Event()
    timers = s.timers(clock)
    guard = threading.Timer(WAIT * 2, token.cancel)  # wrong code fails instead of waiting for an hour
    guard.start()
    try:
        if what == "a backoff":
            with inflight.Mailbox(timers, token) as box:
                box.later("again", 0.05)
                assert box.next() == ("due", "again")
        else:
            # The timer must ignore the first send's dropped deadline and
            # deliver the next one, even if it starts after that drop.
            first = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
            assert inflight.send_one(first, lambda: "ok", cancel=token, timers=timers,
                                     deadline=clock.monotonic() + WAIT) == ("reply", "ok")
            assert s.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
            assert not delivered.is_set()
            activity = s.admit_send("cendat-send-r-w2-1", run_id="r", cancel=token)
            assert inflight.send_one(activity, lambda: gate.wait(WAIT), cancel=token, timers=timers,
                                     deadline=clock.monotonic() + 0.05) == ("deadline", None)
        assert by == ["cendat-timer"]
    finally:
        guard.cancel()
        gate.set()
    s.begin_close()
    assert _ended(s)


def test_a_wait_on_the_real_clock_ends_by_itself_or_by_its_cancel():
    s, token = Supervisor(1), CancelToken()
    timers = s.timers(Clock())
    assert timers.wait(0.01) is False
    threading.Timer(0.01, token.cancel).start()
    assert timers.wait(3600.0, token) is True
    s.begin_close()
    assert _ended(s)


def test_an_owner_ends_its_own_wait_when_the_timers_thread_cannot_start(monkeypatch):
    monkeypatch.setattr(Timers, "NET", 0.01)

    class NoThread(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    s = Supervisor(1)
    timers = s.timers(Clock())
    monkeypatch.setattr(clock_module.threading, "Thread", NoThread)
    assert timers.wait(0.02) is False
    assert not timers.running and s.snapshot() == () and s.lives() == ()


def test_one_register_and_clock_share_one_queue():
    s, clock = Supervisor(1), VirtualClock()
    assert s.timers(clock) is s.timers(clock) and s.timers(Clock()) is not s.timers(clock)


def test_a_clock_with_only_the_time_is_enough():
    class Bare:
        def monotonic(self):
            return Clock().monotonic()

    s = Supervisor(1)
    assert s.timers(Bare()).wait(0.01) is False
    s.begin_close()
    assert _ended(s)
