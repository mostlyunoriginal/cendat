"""The parts of the engine's ownership protocol on their own: the cleanup
branches of the supervisor, an attempt's own cancel and record, the token,
a run's handle, delivery's start, and the engine's starters. Each branch
is reached by making the step it cleans up after fail.

Order is fixed with events and gates; every wait has an outer limit.
"""

import threading

import pytest

from cendat.contracts import RunState, RunStateError
from cendat.engine import CancelToken
from cendat.engine import core as core_module
from cendat.engine import inflight as inflight_module
from cendat.engine.clock import VirtualClock
from cendat.engine.dispatch import EventDispatcher
from cendat.engine.run import RunControl
from cendat.engine.supervisor import Supervisor, ThreadLife
from cendat.testing import Gate, ReferenceEngine, Scenario, Stall, county_case

from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name

#: Late thread entry and cleanup, when CENDAT_TEST_DELAY_THREADS is set.
pytestmark = pytest.mark.usefixtures("delayed_threads")

THREE = {"01": ["001"], "10": ["001"], "44": ["001"]}
WAIT = 10.0
RUN_ID = "r-0123456789abcdef"


class Interrupt(BaseException):
    """Stands for an interruption (``KeyboardInterrupt`` and the like)."""


@pytest.fixture
def make(key):
    engines = []

    def build(*cases, **kw):
        e = ReferenceEngine(Scenario(*cases), kw.pop("credential", key), **kw)
        engines.append(e)
        return e

    yield build
    for e in engines:
        e.close()


def ended(run, timeout=WAIT):
    assert run.wait(timeout), f"run is still {run.state.name}"
    return run


# --------------------------------------------------------------------------
# The supervisor
# --------------------------------------------------------------------------


def test_an_admission_that_fails_part_way_registers_none_of_it():
    s = Supervisor(1)

    class SecondFails(dict):
        def __setitem__(self, key, value):
            if len(self) == 1:
                raise MemoryError()
            super().__setitem__(key, value)

    s._register = SecondFails()
    with pytest.raises(MemoryError):
        s.admit(("run", "cendat-run-x", None, None), ("events", "cendat-events-x", None, None), run_id="x")
    assert s.snapshot() == () and s.count() == 0


def test_a_closer_may_close_again_from_inside_its_own_close():
    s = Supervisor(1)
    me = threading.current_thread()
    with s.closer():
        with s.closer(me):
            assert s._closers[me] == 2
        assert s._closers[me] == 1
    assert me not in s._closers


def test_a_wait_for_a_change_returns_at_once_for_a_change_already_made_or_a_cancel():
    s = Supervisor(1)
    since = s.version
    a = s.register("timer", "cendat-timer")
    s.wait_for_change(since, timeout=3600.0)  # changed since: at once
    token = CancelToken()
    token.cancel()
    s.wait_for_change(s.version, token, timeout=3600.0)  # cancelled: at once

    class Token(CancelToken):
        __slots__ = ()

        def on_cancel(self, callback):
            super().on_cancel(callback)

            def unlink():
                raise RuntimeError("cannot unsubscribe")

            return unlink

    other = Token()
    waiter = threading.Thread(target=s.wait_for_change, args=(s.version, other, 3600.0))
    waiter.start()
    assert s.wait_until(lambda state, acts: bool(s._wakes), WAIT)
    a.end()  # the change wakes it; an unsubscribe that raises does not stop its end
    waiter.join(WAIT)
    assert not waiter.is_alive() and s._wakes == set()


def test_a_thread_life_reads_and_joins_as_its_thread_does():
    s = Supervisor(1)
    life = s.life()
    assert life.name == "" and not life.alive() and "alive" in repr(life)
    go = threading.Event()
    thread = threading.Thread(target=life.wrap(go.wait), args=(WAIT,), name="cendat-test-life", daemon=True)
    life.start(thread)
    assert life.alive() and s.lives() == (life,) and life.name == "cendat-test-life"
    life.join(0.0)  # not returned: comes back at once
    assert life.alive()
    go.set()
    life.join(WAIT)
    assert not life.alive() and "returned" in repr(life) and s.lives() == ()


def test_a_thread_life_whose_start_fails_outright_is_forgotten_and_one_interrupted_is_kept():
    s = Supervisor(1)

    class NoStart(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    gone = s.life()
    with pytest.raises(RuntimeError):
        gone.start(NoStart(target=gone.wrap(lambda: None), daemon=True))
    assert s.lives() == ()

    class Interrupted(threading.Thread):
        def start(self):
            raise Interrupt()

    kept = s.life()
    with pytest.raises(Interrupt):
        kept.start(Interrupted(target=kept.wrap(lambda: None), name="cendat-test-kept", daemon=True))
    assert s.lives() == (kept,)  # there may be a thread: tracked until it marks itself returned
    s.begin_close()
    assert s.state == "closing"
    kept.mark_returned()  # what its thread would do
    assert s.state == "closed"


def test_the_activity_makes_lives_on_its_supervisor():
    s = Supervisor(1)
    a = s.register("timer", "cendat-timer")
    assert isinstance(a.life(), ThreadLife)
    a.end()


# --------------------------------------------------------------------------
# An attempt's own cancel and record
# --------------------------------------------------------------------------


def test_an_attempts_cancel_follows_its_run_and_its_own_flag():
    run = CancelToken()
    token = inflight_module.AttemptCancel(run)
    assert not token.cancelled and not token.abandoned and "False" in repr(token)
    calls = []
    remove = token.on_cancel(lambda: calls.append("removed"))
    remove()
    seen = threading.Event()
    token.on_cancel(seen.set)
    token.off(seen.set)
    assert run._callbacks == [] and token._own._callbacks == []
    assert not token.wait(0.0)
    run.cancel()
    assert token.cancelled and not token.abandoned and token.wait(WAIT) and calls == []
    token.on_cancel(lambda: 1 / 0)  # already cancelled: at once, and a raising callback is ignored
    own = inflight_module.AttemptCancel(None)
    own.cancel()
    assert own.cancelled and own.abandoned
    deferred = inflight_module.AttemptCancel(CancelToken())
    deferred.cancel_deferred()()
    assert deferred.abandoned and deferred.cancel_and_wake() is None


def test_an_attempts_cancel_wait_ends_with_its_run_or_its_time():
    run = CancelToken()
    token = inflight_module.AttemptCancel(run)
    out = []
    waiter = threading.Thread(target=lambda: out.append(token.wait()))
    waiter.start()
    run.cancel_deferred()  # the flag only: the wait reads it
    waiter.join(WAIT)
    assert out == [True]
    assert not inflight_module.AttemptCancel(CancelToken()).wait(0.02)


def test_an_attempt_record_keeps_what_came_first():
    clock = VirtualClock()
    run = CancelToken()
    attempt = inflight_module._Attempt(inflight_module.AttemptCancel(run), clock, 1.0)
    attempt.give_up()  # nothing recorded yet: withdrawn
    clock.advance(2.0)
    assert attempt.dispatch() is None  # given up first: no timeout is recorded over it
    assert attempt.outcome is None and attempt.phase == "abandoned"
    assert attempt.decide(0.0) == ("withdrawn", None)
    later = inflight_module._Attempt(inflight_module.AttemptCancel(run), clock, 1.0)
    assert later.dispatch() is None
    assert later.decide(2.0) == ("deadline", None)
    assert inflight_module._late_failure(later) is None


def test_a_send_whose_preparation_raises_hands_the_exception_to_its_run():
    clock = VirtualClock()
    s, token = Supervisor(1), CancelToken()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
    error = ValueError("the observer broke")

    class Call:
        def observe(self):
            raise error

    assert inflight_module.carry(activity, Call(), cancel=token, clock=clock, deadline=10.0, watch=watch) == ("raised", error)
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_a_send_given_up_before_its_preparation_raised_is_told_once():
    clock = VirtualClock()
    s, token = Supervisor(1), CancelToken()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
    entered, go, told = threading.Event(), threading.Event(), []
    error = ValueError("the observer broke")

    class Call:
        def observe(self):
            entered.set()
            go.wait(WAIT)
            raise error

    def cancel_then_go():
        assert entered.wait(WAIT)
        token.cancel()
        assert s.wait_until(lambda state, acts: any(a.lingering for a in acts), WAIT)
        go.set()

    t = threading.Thread(target=cancel_then_go)
    t.start()
    assert inflight_module.carry(activity, Call(), cancel=token, clock=clock, deadline=10.0, watch=watch,
                                 late=told.append) == ("cancelled", None)
    t.join(WAIT)
    assert s.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
    assert told == [error]
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_a_wait_that_fails_after_its_arming_is_disarmed_by_the_function_it_got(monkeypatch):
    clock = VirtualClock()
    s, token = Supervisor(1), CancelToken()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
    real_thread = threading.Thread

    class NoStart(real_thread):
        def start(self):
            if self.name.startswith("cendat-send-"):
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(threading, "Thread", NoStart)
    with pytest.raises(RuntimeError):
        inflight_module.carry(activity, lambda: "reply", cancel=token, clock=clock, deadline=10.0, watch=watch)
    monkeypatch.setattr(threading, "Thread", real_thread)
    assert watch._waits == {} and token._callbacks == [] and s.count("send") == 0
    watch.forget(threading.Event())  # nothing armed with it: nothing to do
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


# --------------------------------------------------------------------------
# The token, a run's handle, delivery's start
# --------------------------------------------------------------------------


def test_cancel_and_wake_wakes_events_here_and_hands_on_the_rest():
    token = CancelToken()
    wake, ran = threading.Event(), []

    class OwnSet(threading.Event):
        def set(self):  # a subclass that changes set() is not a plain wake
            ran.append("own")
            super().set()

    token.on_cancel(wake.set)
    token.on_cancel(OwnSet().set)
    token.on_cancel(lambda: ran.append("rest"))
    rest = token.cancel_and_wake()
    assert token.cancelled and wake.is_set() and ran == []
    rest()
    rest()  # each callback runs once
    assert ran == ["own", "rest"]
    assert token.cancel_and_wake() is None  # once cancelled: nothing more
    plain = CancelToken()
    plain.on_cancel(threading.Event().set)
    assert plain.cancel_and_wake() is None  # only wakes: nothing to hand on
    plain.off(wake.set)  # not registered: nothing to do


def test_a_run_made_without_an_engine_runs_its_heavier_callbacks_on_a_thread_of_their_own():
    control = RunControl(RUN_ID, None, clock=VirtualClock(), retry=lambda *a, **k: None)
    ran = threading.Event()
    control.cancel_token.on_cancel(ran.set)
    control.cancel_token.on_cancel(lambda: ran.set())
    control.run.cancel()
    assert ran.wait(WAIT)


def test_a_run_whose_deferral_fails_is_still_cancelled():
    def broken(pending):
        raise RuntimeError("no helper")

    control = RunControl(RUN_ID, None, clock=VirtualClock(), retry=lambda *a, **k: None, defer=broken)
    control.cancel_token.on_cancel(lambda: None)
    control.run.cancel()
    assert control.cancelled


def test_a_delivery_start_that_fails_before_it_is_marked_started_raises_as_it_is(monkeypatch):
    d = EventDispatcher(RUN_ID, lambda event: None, start=False)

    class Broken:
        def __enter__(self):
            raise MemoryError()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(d, "_cond", Broken())
    with pytest.raises(MemoryError):
        d.start()
    assert not d._started


def test_a_delivery_tracked_by_a_life_is_started_through_it_and_marks_it_returned():
    s = Supervisor(1)
    life = s.life()
    d = EventDispatcher(RUN_ID, lambda event: None, start=False)
    d.track(life)
    d.start()
    assert life in s.lives()
    d.close()
    assert d.join(WAIT)
    assert life.returned.wait(WAIT) and s.lives() == ()


# --------------------------------------------------------------------------
# The engine's starters
# --------------------------------------------------------------------------


def test_cancel_callbacks_handed_on_after_the_engine_closed_are_dropped(make):
    case = county_case(THREE)
    e = make(case)
    assert e.close(WAIT) == ()
    e._defer_callbacks(lambda: pytest.fail("ran after close"))  # nothing of the engine waits on them
    assert e.supervisor.snapshot() == ()


def test_a_launch_whose_control_cannot_be_made_releases_what_it_holds(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    released = []

    class Lease:
        def release(self):
            released.append(1)

    def interrupted(*a, **kw):
        raise Interrupt()

    monkeypatch.setattr(core_module, "RunControl", interrupted)
    with pytest.raises(Interrupt):
        e._launch(case.query, core_module.RunSettings(), None, None, lease=Lease())
    assert released == [1] and e.supervisor.snapshot() == ()


def test_a_launch_whose_driver_cannot_be_made_releases_what_it_holds(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    released = []

    class Lease:
        def release(self):
            released.append(1)

    def broken(*a, **kw):
        raise MemoryError()

    monkeypatch.setattr(core_module, "_Driver", broken)
    with pytest.raises(MemoryError):
        e._launch(case.query, core_module.RunSettings(), lambda event: None, None, lease=Lease())
    assert released == [1] and e.supervisor.snapshot() == ()


def test_a_launch_whose_bookkeeping_fails_after_it_listed_the_run_unlists_it(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)

    class Runs(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            raise MemoryError()

    e._runs = Runs()
    with pytest.raises(MemoryError):
        e.start(case.query, on_event=lambda event: None)
    assert e._runs == {} and e.supervisor.snapshot() == ()
    assert e.close(WAIT) == ()


def test_close_wakes_plain_waiters_at_once_and_runs_nothing_else_without_a_helper(make):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    woken = threading.Event()
    run._core.cancel.on_cancel(woken.set)
    try:
        assert gate.wait_entered(WAIT)
        assert e.close(WAIT) == ()
        assert woken.is_set() and ended(run).state == RunState.CANCELLED
    finally:
        gate.release()


def test_a_cancel_helper_cannot_be_registered_once_closed():
    s = Supervisor(1)
    s.begin_close()
    with pytest.raises(RunStateError):
        s.register("helper", "cendat-cancel-callbacks")


# --------------------------------------------------------------------------
# The supervisor's waits, at every turn
# --------------------------------------------------------------------------


def test_the_supervisors_waits_look_again_after_a_change_made_while_they_looked():
    s = Supervisor(1)
    a = s.register("timer", "cendat-timer")
    s.begin_close()
    ended_it = []

    def remaining():
        # Called outside the lock: the register changes while the wait looks.
        if not ended_it:
            ended_it.append(1)
            a.end()
        return 3600.0

    assert s.wait_empty(remaining) == ()
    b = Supervisor(1)
    x = b.register("timer", "cendat-timer")
    looks = []

    def changing(state, acts):
        looks.append(1)
        if len(looks) == 1:
            x.end()  # a change made while the predicate looks
        return len(looks) > 1

    assert b.wait_until(changing, WAIT) and len(looks) == 2
    assert not b.wait_until(lambda state, acts: False, 0.0)  # its time runs out
    b.wait_changed(0.0)


def test_a_wait_for_a_change_needs_no_cancel():
    s = Supervisor(1)
    since = s.version
    waiter = threading.Thread(target=s.wait_for_change, args=(since, None, 3600.0))
    waiter.start()
    assert s.wait_until(lambda state, acts: bool(s._wakes), WAIT)
    s.register("timer", "cendat-timer").end()
    waiter.join(WAIT)
    assert not waiter.is_alive()
    import types

    flag = types.SimpleNamespace(cancelled=False)  # a token that cannot be subscribed to: only the time
    s.wait_for_change(s.version, flag, 0.0)


# --------------------------------------------------------------------------
# carry, at every turn
# --------------------------------------------------------------------------


def _carrying(cancel=None, limit=1):
    clock = VirtualClock()
    s = Supervisor(limit)
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=cancel)
    return clock, s, watch, activity


def _finish(s, watch):
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_carry_without_a_cancel_token():
    clock, s, watch, activity = _carrying()
    assert inflight_module.carry(activity, lambda: "reply", cancel=None, clock=clock, deadline=10.0, watch=watch) == ("reply", "reply")
    _finish(s, watch)
    inflight_module.AttemptCancel(None).off(lambda: None)  # nothing to unsubscribe from


def test_carry_whose_wake_cannot_be_made_ends_its_send(monkeypatch):
    import types

    clock, s, watch, activity = _carrying(CancelToken())

    def no_event():
        raise MemoryError()

    proxy = types.SimpleNamespace(**{k: getattr(threading, k) for k in dir(threading) if not k.startswith("__")})
    proxy.Event = no_event
    monkeypatch.setattr(inflight_module, "threading", proxy)
    with pytest.raises(RuntimeError) as info:
        inflight_module.carry(activity, lambda: "reply", cancel=activity.cancel, clock=clock, deadline=10.0, watch=watch)
    monkeypatch.undo()
    assert "nothing was sent" in str(info.value) and activity.ended
    _finish(s, watch)


def test_carry_whose_cleanup_raises_still_accounts_for_its_send(monkeypatch):
    token = CancelToken()
    clock, s, watch, activity = _carrying(token)

    def disarm():
        raise RuntimeError("cannot disarm")

    monkeypatch.setattr(inflight_module.Watch, "arm", lambda self, *a: disarm)
    real_thread = threading.Thread

    class NoStart(real_thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading, "Thread", NoStart)
    with pytest.raises(RuntimeError):
        inflight_module.carry(activity, lambda: "reply", cancel=token, clock=clock, deadline=10.0, watch=watch)
    monkeypatch.undo()
    assert activity.ended and s.count("send") == 0
    _finish(s, watch)


def test_a_late_send_whose_telling_raises_still_ends():
    token = CancelToken()
    clock, s, watch, activity = _carrying(token)
    entered, go = threading.Event(), threading.Event()

    def call():
        entered.set()
        go.wait(WAIT)
        return "late"

    def late(failure):
        raise RuntimeError("cannot tell")

    def cancel_then_go():
        assert entered.wait(WAIT)
        token.cancel()
        assert s.wait_until(lambda state, acts: any(a.lingering for a in acts), WAIT)
        go.set()

    t = threading.Thread(target=cancel_then_go)
    t.start()
    assert inflight_module.carry(activity, call, cancel=token, clock=clock, deadline=10.0, watch=watch, late=late) == ("cancelled", None)
    t.join(WAIT)
    _finish(s, watch)


def test_a_run_whose_clock_fails_after_its_reply_was_recorded_leaves_nothing_lingering():
    recorded = threading.Event()

    class Fails(VirtualClock):
        run_thread = threading.current_thread()

        def monotonic(self):
            if threading.current_thread() is self.run_thread and recorded.is_set():
                raise OSError("the clock cannot be read")
            return super().monotonic()

    clock = Fails()
    s, token = Supervisor(1), CancelToken()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)

    def call():
        return "reply"

    real_complete = inflight_module._Attempt.complete

    def complete(self, outcome):
        told = real_complete(self, outcome)
        recorded.set()
        return told

    import unittest.mock

    with unittest.mock.patch.object(inflight_module._Attempt, "complete", complete):
        try:
            inflight_module.carry(activity, call, cancel=token, clock=clock, deadline=10.0, watch=watch)
        except OSError:
            pass  # the clock failed before the run looked at the record
    assert s.wait_until(lambda state, acts: activity not in acts, WAIT) and not activity.lingering
    attempt = inflight_module._Attempt(inflight_module.AttemptCancel(token), clock, 1.0)
    attempt.complete(("reply", "x"))
    attempt.give_up()  # an outcome is recorded: nothing to give up
    assert attempt.given_up is None
    _finish(s, watch)


# --------------------------------------------------------------------------
# The engine's starters, at every turn
# --------------------------------------------------------------------------


def test_a_preview_whose_delivery_hooks_cannot_be_set_ends_its_delivery(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)

    def broken(self, life):
        raise MemoryError()

    monkeypatch.setattr(EventDispatcher, "track", broken)
    with pytest.raises(MemoryError):
        e.plan(case.query, on_event=lambda event: None)
    assert e.supervisor.snapshot() == () and e.close(WAIT) == ()


def test_a_send_whose_name_cannot_be_read_is_ended_and_says_nothing_was_sent(make):
    case = county_case(THREE)
    e = make(case)
    ended_it = []

    class Activity:
        @property
        def name(self):
            raise MemoryError()

        def end(self):
            ended_it.append(1)

    with pytest.raises(inflight_module.SendNotHandedOver) as info:
        e._carry(Activity(), lambda: None, CancelToken(), 10.0, None)
    assert not info.value.may_be_sent and ended_it == [1] and e.redactor.count == 1


def test_a_close_that_fails_before_it_hands_on_its_helper_ends_the_helper(make, monkeypatch):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    try:
        assert gate.wait_entered(WAIT)

        def broken():
            raise RuntimeError("cannot release the key")

        e._release_current = broken
        with pytest.raises(RuntimeError):
            e.close(WAIT)
        assert not any(a.kind == "helper" for a in e.supervisor.snapshot())
    finally:
        gate.release()
    e._release_current = lambda: None
    assert ended(run).state.terminal and e.close(WAIT) == ()


def test_a_launch_whose_cleanup_raises_still_leaves_nothing(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)

    def broken(credential):
        raise RuntimeError("bookkeeping")

    def close_raises(self):
        raise RuntimeError("cannot close")

    monkeypatch.setattr(e, "_fingerprint", broken)
    monkeypatch.setattr(EventDispatcher, "close", close_raises)
    with pytest.raises(RuntimeError):
        e.start(case.query, on_event=lambda event: None)
    monkeypatch.undo()
    assert e.supervisor.snapshot() == ()


def test_a_thread_of_the_engine_started_without_a_life_is_named_and_joined_until_it_returns(make):
    case = county_case(THREE)
    e = make(case)
    ended_it, go = threading.Event(), threading.Event()
    report = []

    def fetch():
        (activity,) = [a for a in e.supervisor.snapshot() if a.kind == "fetch"]
        activity.end()  # its last act on the register; it goes on returning
        ended_it.set()
        go.wait(WAIT)
        report.append(e.close(0.0))  # a closer that is itself that thread

    thread = threading.Thread(target=fetch, name="cendat-fetch-test", daemon=True)
    e.supervisor.admit(("fetch", thread.name, None, thread))
    other = e.supervisor.register("helper", "cendat-test-other")  # keeps the register from emptying
    thread.start()
    assert ended_it.wait(WAIT)
    # Something is still registered: the returning thread is named, not joined.
    assert e.close(0.05) == ("cendat-test-other", "cendat-fetch-test")
    other.end()
    assert "cendat-fetch-test" in e.close(0.05) and e.supervisor.state == "closing"
    go.set()
    thread.join(WAIT)
    assert report == [()] and e.close(WAIT) == () and e.supervisor.state == "closed"


def test_a_delivery_whose_start_is_interrupted_after_its_thread_took_over_goes_on(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    real_thread = threading.Thread
    raised = []

    class Interrupted(real_thread):
        def start(self):
            super().start()
            if self.name.startswith("cendat-events-") and not raised:
                # Its thread has taken delivery over (it marks its entry running).
                assert e.supervisor.wait_until(
                    lambda state, acts: any(a.kind == "events" and a.state == "running" for a in acts), WAIT)
                raised.append(1)
                raise Interrupt()

    monkeypatch.setattr(threading, "Thread", Interrupted)
    events = []
    with pytest.raises(Interrupt):
        e.start(case.query, on_event=events.append)
    monkeypatch.undo()
    (run,) = e.runs()
    assert ended(run).state.terminal
    assert e.close(WAIT) == () and e.supervisor.state == "closed"


# --------------------------------------------------------------------------
# Older corners of the same parts
# --------------------------------------------------------------------------


def test_an_engine_closes_itself_at_the_end_of_a_with_block(make):
    case = county_case(THREE)
    e = make(case)
    with e as same:
        assert same is e
    assert e.supervisor.state == "closed"


def test_a_hold_whose_gate_gives_up_answers_rather_than_hangs():
    class GivesUp:
        released = False

        def enter(self, cancel, until=None):
            return False  # its own safety net passed: neither released nor cancelled

    class Context:
        cancel = None
        deadline = 300.0

    assert inflight_module.hold(GivesUp(), Context, VirtualClock(), 0.0) == "released"


@pytest.mark.parametrize("failure", ["interruption", "logging"])
def test_a_timer_that_stops_on_a_failure_can_start_again(monkeypatch, failure):
    import logging

    broke = threading.Event()

    class Breaks(VirtualClock):
        def monotonic(self):
            if threading.current_thread().name == "cendat-timer" and not broke.is_set():
                broke.set()
                raise (Interrupt() if failure == "interruption" else OSError("the clock cannot be read"))
            return super().monotonic()

    if failure == "logging":
        def warning(*a, **kw):
            raise RuntimeError("the log cannot be written")

        monkeypatch.setattr(logging.getLogger("cendat.engine"), "warning", warning)
    if failure == "interruption":
        # The interruption ends the timer's thread; it is reported there, not here.
        monkeypatch.setattr(threading, "excepthook", lambda args: None)
    clock = Breaks()
    s = Supervisor(1)
    watch = inflight_module.Watch(clock, s)
    disarm = watch.arm(100.0, None, threading.Event())
    assert broke.wait(WAIT)
    assert s.wait_until(lambda state, acts: not acts and not watch.running, WAIT)
    disarm()
    wake = threading.Event()
    clock.advance(1.0)
    later = watch.arm(0.5, None, wake)  # past due: a new timer notices it
    assert wake.wait(WAIT)
    later()
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT) and not watch.running


def test_a_cancel_callback_that_raises_does_not_stop_the_others_on_the_helper(make):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    after = threading.Event()

    def interrupted():
        raise Interrupt()  # the token runs the rest, then raises it; the helper goes on

    run._core.cancel.on_cancel(interrupted)
    run._core.cancel.on_cancel(lambda: after.set())
    try:
        assert gate.wait_entered(WAIT)
        assert e.close(WAIT) == ()
        assert after.is_set() and ended(run).state == RunState.CANCELLED
    finally:
        gate.release()


def test_a_run_that_cannot_start_still_ends_failed_when_its_first_event_cannot_be_made(make, monkeypatch):
    from cendat.engine.run import RunControl as Control

    case = county_case(THREE)
    e = make(case)
    real_thread = threading.Thread

    class NoRun(real_thread):
        def start(self):
            if self.name.startswith("cendat-run-"):
                raise RuntimeError("can't start new thread")
            super().start()

    def begin(self, digest):
        raise RuntimeError("cannot announce the run")

    monkeypatch.setattr(threading, "Thread", NoRun)
    monkeypatch.setattr(Control, "begin", begin)
    run = e.start(case.query)
    monkeypatch.undo()
    assert ended(run).state == RunState.FAILED and e.close(WAIT) == ()


def test_a_token_raises_the_first_of_several_interruptions_once_every_callback_has_run():
    token = CancelToken()
    ran = []

    def first():
        ran.append(1)
        raise Interrupt("first")

    def second():
        ran.append(2)
        raise Interrupt("second")

    token.on_cancel(first)
    token.on_cancel(second)
    with pytest.raises(Interrupt) as info:
        token.cancel()
    assert ran == [1, 2] and str(info.value) == "first"
