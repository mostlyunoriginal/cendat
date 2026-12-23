"""Who owns each activity of the engine, from its admission to its end.

* A send is reserved, then dispatched (its thread claims the right to enter
  the transport immediately before entering it), or abandoned: an attempt
  the run gave up first never becomes a request.
* Reply, cancel and deadline are one decision, made from the moment the
  send's thread recorded on the engine's clock.
* Handing an activity to its thread is covered from end to end: a failure
  before the thread has taken it over ends it and gives back what it held;
  once the thread has taken it over, only the thread ends it.
* Closed is final, ``close()`` tells the truth, a preview is owned from its
  first act to its last, and event delivery says what it is doing.

Order is fixed with gates, events, barriers and the virtual clock; no test
rests on a sleep being long enough or on nothing having happened within
some interval. Every wait has an outer limit, so a wrong ordering fails in
seconds instead of hanging.
"""

import logging
import threading

import pytest

from cendat.contracts import (
    AttemptFinished,
    CendatError,
    EngineSettings,
    Plan,
    PlanReady,
    RunFinished,
    RunSettings,
    RunStarted,
    RunState,
    RunStateError,
    event_problems,
)
from cendat.engine import CancelToken, Credential
from cendat.engine import core as core_module
from cendat.engine import inflight as inflight_module
from cendat.engine import supervisor as supervisor_module
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.dispatch import EventDispatcher
from cendat.engine.supervisor import Supervisor
from cendat.testing import TEST_KEY, Gate, ReferenceEngine, Scenario, Stall, county_case

from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name

#: Late thread entry and cleanup, when CENDAT_TEST_DELAY_THREADS is set.
pytestmark = pytest.mark.usefixtures("delayed_threads")

THREE = {"01": ["001"], "10": ["001"], "44": ["001"]}
ONE = {"10": ["001"]}
#: The outer limit on a wait for something that must happen.
WAIT = 10.0
DEADLINE = RunSettings(timeout=1.0, deadline=1.0)


class Interrupt(BaseException):
    """Stands for an interruption (``KeyboardInterrupt`` and the like)
    arriving on a thread at a chosen point."""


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


class Events:
    def __init__(self):
        self.events = []
        self.finished = threading.Event()

    def __call__(self, event):
        self.events.append(event)
        if isinstance(event, RunFinished):
            self.finished.set()


def ended(run, timeout=WAIT):
    assert run.wait(timeout), f"run is still {run.state.name}"
    return run


def _catch(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


def _no_sends(e, timeout=WAIT):
    return e.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), timeout)


def _accounted(e):
    """The engine's count of sends is the transport's own count, and is the
    number of sends on its register."""
    sends = [a for a in e.supervisor.snapshot() if a.kind == "send"]
    return e.in_flight() == e.transport.wire.in_flight() == len(sends)


def _until(predicate, timeout=WAIT):
    """Wait, looking every millisecond, until ``predicate()`` holds: a
    barrier on a state no event announces."""
    done = threading.Event()
    end = Clock().monotonic() + timeout
    while not predicate():
        if Clock().monotonic() > end:
            return False
        done.wait(0.001)
    return True


def _attempts(result):
    (work,) = [w for w in result.coverage.work if w.work.kind == "data"]
    return work.attempts


# --------------------------------------------------------------------------
# A send that was given up never goes out
# --------------------------------------------------------------------------


def test_an_attempt_given_up_before_its_thread_entered_the_transport_is_never_sent(make, monkeypatch):
    case = county_case(ONE)
    clock = VirtualClock()
    e = make(case, clock=clock)
    held, go = threading.Event(), threading.Event()
    real_thread = threading.Thread

    class HeldBeforeItsCall(real_thread):
        def run(self):
            # The first data send's thread waits here, before anything of
            # its own, as a thread the system has not scheduled yet would.
            if self.name.startswith("cendat-send-") and "-metadata-" not in self.name and not held.is_set():
                held.set()
                go.wait(WAIT)
            super().run()

    monkeypatch.setattr(threading, "Thread", HeldBeforeItsCall)
    entries = []
    real_send = e.transport.send

    def counted(request, context):
        entries.append((request.endpoint, context.trace.attempt))
        return real_send(request, context)

    monkeypatch.setattr(e.transport, "send", counted)
    run = e.start(case.query, settings=DEADLINE)
    try:
        assert held.wait(WAIT)
        clock.advance(30.0)  # the first attempt passes its deadline before its thread runs
        assert ended(run).state == RunState.COMPLETED  # by its retry
        first, second = _attempts(run.result())
        assert first.outcome == "retryable" and first.kind == "connection_error" and second.outcome == "ok"
    finally:
        go.set()
    assert _no_sends(e)
    # Only the retry became a request; the abandoned attempt never did.
    assert [n for endpoint, n in entries if endpoint == "data"] == [2]
    assert _accounted(e) and e.close(WAIT) == ()


# --------------------------------------------------------------------------
# Reply, cancel or deadline: one decision
# --------------------------------------------------------------------------


def test_a_reply_completed_after_its_deadline_is_a_timeout_whatever_the_run_saw_first(make, monkeypatch):
    case = county_case(ONE)
    clock = VirtualClock()
    e = make(case, clock=clock)
    real_send = e.transport.send
    slow = []

    def thirty_seconds(request, context):
        if request.endpoint == "data" and not slow:
            slow.append(1)
            clock.advance(30.0)  # the reply takes 30 seconds under a 1-second deadline
        return real_send(request, context)

    monkeypatch.setattr(e.transport, "send", thirty_seconds)
    run = ended(e.start(case.query, settings=DEADLINE))
    first, second = _attempts(run.result())
    assert first.outcome == "retryable" and first.kind == "connection_error" and first.status is None
    assert second.outcome == "ok" and run.state == RunState.COMPLETED
    assert _no_sends(e) and e.close(WAIT) == ()


class _PausingClock(VirtualClock):
    """A virtual clock that holds one thread's next reading at a gate."""

    def __init__(self):
        super().__init__()
        self.thread = None
        self.paused = threading.Event()
        self.go = threading.Event()
        self.reads = 0

    def monotonic(self):
        if threading.current_thread() is self.thread:
            self.reads += 1
            if not self.paused.is_set():
                self.paused.set()
                self.go.wait(WAIT)
        return super().monotonic()


def _bare(limit=4):
    s = Supervisor(limit)
    token = CancelToken()
    return s, token


def test_a_reply_recorded_in_time_is_the_reply_even_if_the_clock_moved_while_the_run_was_deciding():
    clock = _PausingClock()
    s, token = _bare()
    watch = inflight_module.Watch(clock, s)
    clock.thread = threading.current_thread()  # the run's thread: its reading is held
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)

    def call():
        assert clock.paused.wait(WAIT)  # the run is between its checks
        return "reply"

    def move_the_clock():
        # Once the send has recorded its reply (at time 0) and ended, the
        # clock passes the deadline, then the run reads it.
        assert s.wait_until(lambda state, acts: activity not in acts, WAIT)
        clock.advance(2.0)
        clock.go.set()

    mover = threading.Thread(target=move_the_clock)
    mover.start()
    try:
        assert inflight_module.carry(activity, call, cancel=token, clock=clock, deadline=1.0, watch=watch) == ("reply", "reply")
    finally:
        clock.go.set()
        mover.join(WAIT)
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_a_reply_completed_exactly_at_its_deadline_is_the_reply():
    clock = VirtualClock()
    s, token = _bare()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)

    def call():
        clock.advance(1.0)  # the reply completes at the deadline: equality goes to the reply
        return "reply"

    assert inflight_module.carry(activity, call, cancel=token, clock=clock, deadline=1.0, watch=watch) == ("reply", "reply")
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_a_cancel_before_the_reply_was_recorded_wins_over_the_reply():
    clock = VirtualClock()
    s, token = _bare()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)

    def call():
        token.cancel()
        return "reply"

    assert inflight_module.carry(activity, call, cancel=token, clock=clock, deadline=10.0, watch=watch) == ("cancelled", None)
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_an_exception_after_the_run_gave_up_is_always_told_once(monkeypatch):
    clock = VirtualClock()
    s, token = _bare()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
    entered, marking, told = threading.Event(), threading.Event(), []
    real_mark = s._mark_lingering

    def mark_late(a):
        # The run has given up and is about to mark the send lingering; the
        # send raises and ends first.
        marking.set()
        s.wait_until(lambda state, acts: a not in acts, WAIT)
        real_mark(a)

    monkeypatch.setattr(s, "_mark_lingering", mark_late)
    error = ValueError("late")

    def call():
        entered.set()  # on the wire; only now does the clock pass the deadline
        assert marking.wait(WAIT)
        raise error

    def past_the_deadline():
        assert entered.wait(WAIT)
        clock.advance(5.0)

    mover = threading.Thread(target=past_the_deadline)
    mover.start()
    try:
        assert inflight_module.carry(activity, call, cancel=token, clock=clock, deadline=1.0, watch=watch,
                                     late=told.append) == ("deadline", None)
    finally:
        entered.set()
        marking.set()
        mover.join(WAIT)
    assert s.wait_until(lambda state, acts: activity not in acts, WAIT)
    assert told == [error]
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_a_raising_send_releases_its_hold_then_ends_once():
    clock = VirtualClock()
    s, token = _bare()
    watch = inflight_module.Watch(clock, s)
    order, real_end = [], s._end

    def end(a):
        order.append(("end", a.name))
        real_end(a)

    s._end = end
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
    error = ValueError("broken")

    def call():
        raise error

    verdict = inflight_module.carry(activity, call, cancel=token, clock=clock, deadline=10.0, watch=watch,
                    release=lambda: order.append(("released", activity.name)))
    assert verdict == ("raised", error)
    assert s.wait_until(lambda state, acts: activity not in acts, WAIT)
    assert [x for x in order if x[1] == activity.name] == [("released", activity.name), ("end", activity.name)]
    assert s.count("send") == 0
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


# --------------------------------------------------------------------------
# Handing a send to its thread is covered from end to end
# --------------------------------------------------------------------------


def _first_from_a_run_thread(state):
    if state and threading.current_thread().name.startswith("cendat-run-"):
        state.pop()
        return True
    return False


@pytest.mark.parametrize("step", ["construction", "subscription", "arming", "start", "interrupted-start"])
def test_a_send_whose_hand_over_fails_at_any_step_gives_back_its_place(make, monkeypatch, step):
    case = county_case(THREE)
    gate = Gate("metadata")
    if step == "interrupted-start":
        case.on("metadata", Stall(gate, ignore_cancel=True))
    e = make(case, settings=EngineSettings(max_in_flight=1))
    real_thread = threading.Thread
    once = [1]

    class Failing(real_thread):
        def __init__(self, *a, **kw):
            if step == "construction" and str(kw.get("name", "")).startswith("cendat-send-") and once:
                once.pop()
                raise RuntimeError("can't make a thread")
            super().__init__(*a, **kw)

        def start(self):
            if not self.name.startswith("cendat-send-") or not once:
                return super().start()
            once.pop()
            if step == "start":
                raise RuntimeError("can't start new thread")
            super().start()
            # The thread is up and has the send on the wire; an
            # interruption arrives before start() has returned.
            assert gate.wait_entered(WAIT)
            raise Interrupt()

    monkeypatch.setattr(threading, "Thread", Failing)
    if step == "subscription":
        real_on_cancel = CancelToken.on_cancel

        def on_cancel(self, callback):
            if _first_from_a_run_thread(once):
                raise RuntimeError("can't subscribe")
            return real_on_cancel(self, callback)

        monkeypatch.setattr(CancelToken, "on_cancel", on_cancel)
    if step == "arming":
        real_arm = inflight_module.Watch.arm

        def arm(self, *a, **kw):
            if _first_from_a_run_thread(once):
                raise RuntimeError("can't arm")
            return real_arm(self, *a, **kw)

        monkeypatch.setattr(inflight_module.Watch, "arm", arm)
    try:
        first = ended(e.start(case.query))
        assert first.state == RunState.FAILED and not once  # the failure was met
        if step == "interrupted-start":
            # The send is on the wire: it keeps its place, counted once.
            assert e.in_flight() == 1 and _accounted(e)
            (send,) = [a for a in e.supervisor.snapshot() if a.kind == "send"]
            assert send.lingering and send.state == "running"
    finally:
        gate.release()
    assert _no_sends(e) and _accounted(e) and e.in_flight() == 0
    # The place came back: under a limit of one, the next run sends.
    assert ended(e.start(case.query)).state == RunState.COMPLETED
    # Its last send's thread may still be ending it when the run ends.
    assert _no_sends(e) and _accounted(e) and e.close(WAIT) == ()


# --------------------------------------------------------------------------
# Handing a run, its delivery, the helper and the timer to their threads
# --------------------------------------------------------------------------


def _failing_thread(monkeypatch, prefix, *, at="construction", after=None):
    """Make threads named ``prefix...`` fail once: at construction, at
    start, or with an interruption during start (before the thread runs,
    or once ``after()`` holds)."""
    real_thread = threading.Thread
    once = [1]

    class Failing(real_thread):
        def __init__(self, *a, **kw):
            if at == "construction" and str(kw.get("name", "")).startswith(prefix) and once:
                once.pop()
                raise RuntimeError("can't make a thread")
            super().__init__(*a, **kw)

        def start(self):
            if at == "construction" or not self.name.startswith(prefix) or not once:
                return super().start()
            once.pop()
            if at == "start":
                raise RuntimeError("can't start new thread")
            if at == "interrupted-before":
                raise Interrupt()
            super().start()
            assert _until(after)
            raise Interrupt()

    monkeypatch.setattr(threading, "Thread", Failing)
    return once


@pytest.mark.parametrize("at", ["construction", "start", "interrupted-before"])
def test_a_run_whose_thread_cannot_be_handed_over_fails_with_its_events_in_order(make, monkeypatch, at):
    case = county_case(THREE)
    e = make(case)
    once = _failing_thread(monkeypatch, "cendat-run-", at=at)
    events = Events()
    if at == "interrupted-before":
        with pytest.raises(Interrupt):
            e.start(case.query, on_event=events)
        (run,) = e.runs()
    else:
        run = e.start(case.query, on_event=events)
    assert not once and ended(run).state == RunState.FAILED
    with pytest.raises(CendatError) as info:
        run.result()
    assert info.value.codes == ("engine.internal",)
    assert events.finished.wait(WAIT)
    assert [type(x) for x in events.events] == [RunStarted, RunFinished]
    assert event_problems(events.events, "run") == []
    assert e.supervisor.wait_until(lambda state, acts: not acts, WAIT) and e.redactor.count == 1
    if at == "interrupted-before":
        # An interrupted start may have made a thread that has not been
        # scheduled yet: nothing tells it from one never made, so close()
        # names it and the engine stays closing. (An ordinary exception
        # from start() made none: "start" closes with nothing named.)
        assert e.close(0.05) == (f"cendat-run-{run.id}",) and e.supervisor.state == "closing"
    else:
        assert e.close(WAIT) == () and e.supervisor.state == "closed"


def _held_run_threads(monkeypatch):
    """Hold every run's thread once it has taken its run over, until the
    returned event is set: ``taken`` is set as each takes over, a barrier
    that stays true however late the starter looks."""
    from cendat.engine import driver as driver_module

    taken, go = threading.Event(), threading.Event()
    real_run = driver_module._Driver.run

    def run(self):
        taken.set()
        go.wait(WAIT)
        return real_run(self)

    monkeypatch.setattr(driver_module._Driver, "run", run)
    return taken, go


def test_a_run_whose_start_is_interrupted_after_its_thread_took_it_goes_on(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    taken, go = _held_run_threads(monkeypatch)
    _failing_thread(monkeypatch, "cendat-run-", at="interrupted-after", after=taken.is_set)
    try:
        with pytest.raises(Interrupt):
            e.start(case.query)
        (run,) = e.runs()
        assert not run.state.terminal  # the thread has it and goes on
    finally:
        go.set()
    assert ended(run).state == RunState.COMPLETED
    assert e.supervisor.wait_until(lambda state, acts: not acts, WAIT) and e.close(WAIT) == ()


def test_a_run_whose_event_delivery_cannot_be_made_is_the_librarys_error(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    once = _failing_thread(monkeypatch, "cendat-events-")
    out = _catch(lambda: e.start(case.query, on_event=lambda event: None))
    assert not once and isinstance(out, CendatError) and out.codes == ("engine.internal",)
    assert e.supervisor.snapshot() == () and e.redactor.count == 1
    assert e.close(WAIT) == ()


@pytest.mark.parametrize("at", ["construction", "start"])
def test_a_cancel_helper_whose_thread_cannot_be_handed_over_leaves_close_truthful(make, monkeypatch, at):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    run._core.cancel.on_cancel(lambda: None)  # something for the helper to run
    assert gate.wait_entered(WAIT)
    once = _failing_thread(monkeypatch, "cendat-cancel-callbacks", at=at)
    try:
        assert e.close(WAIT) == ()  # the flags are set: the run ends without its callbacks
        assert not once and ended(run).state == RunState.CANCELLED
        assert e.supervisor.state == "closed" and e.supervisor.snapshot() == ()
    finally:
        gate.release()


def test_a_timer_whose_thread_cannot_be_made_leaves_nothing_registered_and_can_start_again(make, monkeypatch):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    clock = VirtualClock()
    e = make(case, clock=clock)
    once = _failing_thread(monkeypatch, "cendat-timer")
    events = Events()
    run = e.start(case.query, settings=DEADLINE, on_event=events)
    try:
        assert gate.wait_entered(WAIT)
        assert not once and not any(a.kind == "timer" and a.state == "registered" for a in e.supervisor.snapshot())
        clock.advance(30.0)  # each wait checks its own deadline
        assert ended(run).state == RunState.COMPLETED
    finally:
        gate.release()
    assert _no_sends(e)
    assert e.supervisor.wait_until(lambda state, acts: not acts, WAIT) and not e._watch.running
    assert e.close(WAIT) == ()


# --------------------------------------------------------------------------
# Closed is final
# --------------------------------------------------------------------------


def test_close_cannot_be_reached_before_the_first_closers_helper_has_ended(make, monkeypatch):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    called = threading.Event()
    run._core.cancel.on_cancel(called.set)
    assert gate.wait_entered(WAIT)
    at_helper, go = threading.Event(), threading.Event()
    real_start_helper = core_module.CoreEngine._start_helper

    def held(self, *a):
        # Between the cancel (the flags are set) and the helper's start.
        at_helper.set()
        go.wait(WAIT)
        return real_start_helper(self, *a)

    monkeypatch.setattr(core_module.CoreEngine, "_start_helper", held)
    first = []
    closer = threading.Thread(target=lambda: first.append(e.close(WAIT)))
    closer.start()
    try:
        assert at_helper.wait(WAIT)
        # The run, its dropped send and the timer end meanwhile.
        assert ended(run).state == RunState.CANCELLED
        assert e.supervisor.wait_until(lambda state, acts: all(a.kind == "helper" for a in acts), WAIT)
        second = e.close(0.05)
        assert second == ("cendat-cancel-callbacks",) and e.supervisor.state == "closing"
    finally:
        go.set()
        gate.release()
    closer.join(WAIT)
    assert first == [()] and called.is_set()
    assert e.supervisor.state == "closed" and e.supervisor.snapshot() == ()


def test_closed_is_final_and_nothing_is_registered_into_it():
    s = Supervisor(1)
    a = s.register("timer", "cendat-timer")
    s.begin_close()
    assert s.state == "closing"
    a.end()
    assert s.state == "closed"
    with pytest.raises(RunStateError) as info:
        s.register("timer", "cendat-timer")
    assert info.value.codes == ("run.bad_state",)
    with pytest.raises(RunStateError):
        s.admit(("run", "cendat-run-x", None, None))
    assert s.begin_close_with_helper("cendat-cancel-callbacks") == ((), None)
    assert s.state == "closed" and s.snapshot() == ()


def test_only_admit_send_admits_a_send():
    s = Supervisor(1)
    with pytest.raises(ValueError):
        s.admit(("send", "cendat-send-x-1", None, None))
    with pytest.raises(ValueError):
        s.register("send", "cendat-send-x-1")
    assert s.count("send") == 0 and s.snapshot() == ()
    assert s.admit_send("cendat-send-x-1", run_id="x", cancel=None) is not None
    assert s.admit_send("cendat-send-x-2", run_id="x", cancel=None) is None


# --------------------------------------------------------------------------
# close(timeout) tells the truth
# --------------------------------------------------------------------------


def test_close_names_a_thread_whose_activity_ended_but_that_has_not_returned(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    returning, go = threading.Event(), threading.Event()
    names = []
    real_end = supervisor_module.Activity.end

    def end(self):
        real_end(self)
        # The first send's thread is held after ending its activity, as a
        # thread whose clean-up after its last act is slow would be.
        if self.kind == "send" and self.thread is threading.current_thread() and not returning.is_set():
            names.append(self.name)
            returning.set()
            go.wait(WAIT)

    monkeypatch.setattr(supervisor_module.Activity, "end", end)
    run = e.start(case.query)
    try:
        assert returning.wait(WAIT) and ended(run).state == RunState.COMPLETED
        assert e.supervisor.wait_until(lambda state, acts: not acts, WAIT)
        left = e.close(0.05)
        # The register is empty, but a thread of the engine is alive: the
        # engine is still closing, and close() names it.
        assert names[0] in left and e.supervisor.state == "closing"
    finally:
        go.set()
    assert e.close(WAIT) == () and e.supervisor.state == "closed"


def test_the_timer_reads_its_clock_outside_its_lock():
    entered, go = threading.Event(), threading.Event()

    class SlowClock(VirtualClock):
        def monotonic(self):
            if threading.current_thread().name == "cendat-timer" and not entered.is_set():
                entered.set()
                go.wait(WAIT * 3)
            return super().monotonic()

    s = Supervisor(1)
    watch = inflight_module.Watch(SlowClock(), s)
    disarm = watch.arm(100.0, None, threading.Event())
    stopper = threading.Thread(target=watch.stop_when_idle)
    try:
        assert entered.wait(WAIT)  # the timer is inside its clock
        stopper.start()
        stopper.join(WAIT)
        assert not stopper.is_alive(), "stop_when_idle() waited for the timer's clock"
    finally:
        go.set()
        disarm()
        stopper.join(WAIT)
    assert s.wait_until(lambda state, acts: not acts, WAIT) and not watch.running


def test_a_logging_handler_that_raises_does_not_replace_the_report(make):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate, ignore_cancel=True), where={"state": "10"})
    e = make(case)

    class Broken(logging.Handler):
        def emit(self, record):
            raise OSError("the log cannot be written")

    log = logging.getLogger("cendat.engine")
    handler = Broken(level=logging.WARNING)
    log.addHandler(handler)
    run = e.start(case.query)
    try:
        assert gate.wait_entered(WAIT)
        left = e.close(0.05)
        assert any(name.startswith("cendat-send-") for name in left)
    finally:
        log.removeHandler(handler)
        gate.release()
    assert ended(run).state == RunState.CANCELLED and e.close(WAIT) == ()


def test_close_from_a_previews_callback_reports_the_preview_without_waiting_for_it(make):
    case = county_case(THREE)
    e = make(case)
    out = []

    def callback(event):
        if isinstance(event, PlanReady):
            out.append((e.close(WAIT * 3), threading.current_thread().name))

    plan = e.plan(case.query, on_event=callback)  # it committed its plan before PlanReady
    assert isinstance(plan, Plan)
    ((left, me),) = out
    assert len(left) == 1 and left[0].startswith("cendat-plan-") and me not in left
    assert e.supervisor.wait_until(lambda state, acts: state == "closed" and not acts, WAIT)


# --------------------------------------------------------------------------
# A preview is owned from its first act to its last
# --------------------------------------------------------------------------


def test_a_preview_reading_its_metadata_is_on_the_register(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    entered, go = threading.Event(), threading.Event()
    real_facts = ReferenceEngine._facts

    def held(self, query, **kwargs):
        entered.set()
        go.wait(WAIT)
        return real_facts(self, query, **kwargs)

    monkeypatch.setattr(ReferenceEngine, "_facts", held)
    out = []
    preview = threading.Thread(target=lambda: out.append(_catch(lambda: e.plan(case.query))))
    preview.start()
    try:
        assert entered.wait(WAIT)
        left = e.close(0.05)
        assert len(left) == 1 and left[0].startswith("cendat-plan-") and e.supervisor.state == "closing"
    finally:
        go.set()
        preview.join(WAIT)
    assert isinstance(out[0], RunStateError) and out[0].codes == ("run.bad_state",)
    assert e.close(WAIT) == () and e.supervisor.state == "closed"


def test_a_preview_interrupted_while_it_waits_for_its_delivery_is_off_the_register(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    real_join = EventDispatcher.join

    def interrupted(self, timeout=None):
        real_join(self, WAIT)
        raise Interrupt()

    monkeypatch.setattr(EventDispatcher, "join", interrupted)
    with pytest.raises(Interrupt):
        e.plan(case.query, on_event=lambda event: None)
    assert not any(a.kind == "preview" for a in e.supervisor.snapshot())
    monkeypatch.setattr(EventDispatcher, "join", real_join)
    assert e.close(WAIT) == ()


def test_a_preview_whose_unsubscribe_raises_is_off_the_register(make):
    case = county_case(THREE)
    e = make(case)

    class Token(CancelToken):
        __slots__ = ()

        def on_cancel(self, callback):
            super().on_cancel(callback)

            def unlink():
                raise RuntimeError("cannot unsubscribe")

            return unlink

    _catch(lambda: e.plan(case.query, cancel=Token()))
    assert not any(a.kind == "preview" for a in e.supervisor.snapshot())
    assert e.close(WAIT) == ()


# --------------------------------------------------------------------------
# Event delivery says what it is doing; every kind is marked running
# --------------------------------------------------------------------------


def test_every_kind_of_activity_is_marked_running_by_whatever_carries_it(make, monkeypatch):
    case = county_case(THREE)
    gate = Gate()
    e = make(case)
    seen, real_mark = set(), e.supervisor._mark_running

    def mark(activity):
        real_mark(activity)
        if activity.state == "running":
            seen.add(activity.kind)

    monkeypatch.setattr(e.supervisor, "_mark_running", mark)
    states = []

    def delivering(event):
        me = threading.current_thread()
        states.append(tuple(a.state for a in e.supervisor.snapshot() if a.kind == "events" and a.thread is me))

    events = Events()
    ended(e.start(case.query, on_event=lambda event: (delivering(event), events(event))))
    assert events.finished.wait(WAIT)
    e.plan(case.query, on_event=delivering)
    case.on("data", Stall(gate), where={"state": "10"})
    run = e.start(case.query)
    run._core.cancel.on_cancel(lambda: None)  # the helper has a callback to run
    try:
        assert gate.wait_entered(WAIT)
        assert e.close(WAIT) == ()
    finally:
        gate.release()
    assert states and set(states) == {("running",)}  # callbacks run while their delivery is running
    assert seen == {"run", "events", "preview", "send", "timer", "helper"}


def test_the_timer_is_one_activity_named_for_it(make):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    try:
        assert gate.wait_entered(WAIT)
        assert e.supervisor.wait_until(lambda state, acts: any(a.kind == "timer" for a in acts), WAIT)
        (timer,) = [a for a in e.supervisor.snapshot() if a.kind == "timer"]
        assert timer.name == "cendat-timer" and timer.thread is not None and timer.thread.name == "cendat-timer"
    finally:
        gate.release()
    assert ended(run).state == RunState.COMPLETED and e.close(WAIT) == ()


# --------------------------------------------------------------------------
# A send whose transport raises gives its place back
# --------------------------------------------------------------------------


def test_a_send_whose_transport_raises_gives_its_place_back(make, monkeypatch):
    case = county_case(THREE)
    e = make(case, settings=EngineSettings(max_in_flight=1))
    real_send = e.transport.send
    raised = []

    def broken_once(request, context):
        if not raised:
            raised.append(threading.current_thread().name)
            raise ValueError("a transport that breaks")
        return real_send(request, context)

    monkeypatch.setattr(e.transport, "send", broken_once)
    assert ended(e.start(case.query)).state == RunState.FAILED and raised
    assert _no_sends(e) and _accounted(e) and e.in_flight() == 0
    # Under a limit of one, the next send is admitted.
    assert ended(e.start(case.query)).state == RunState.COMPLETED
    assert _no_sends(e) and _accounted(e) and e.close(WAIT) == ()


# --------------------------------------------------------------------------
# The timer
# --------------------------------------------------------------------------


def _asleep(watch, idle):
    """Wait until the timer's thread says it is asleep: with nothing armed
    (``idle``), or towards a real-clock deadline. It says so under its lock
    and holds the lock until it waits, so a wait armed after this sees it
    asleep."""
    if idle:
        return _until(lambda: watch._asleep == "idle")
    return _until(lambda: isinstance(watch._asleep, float))


def test_a_wait_armed_while_the_timer_sleeps_with_nothing_armed_wakes_it():
    s = Supervisor(1)
    watch = inflight_module.Watch(Clock(), s)
    watch.IDLE = 3600.0  # unless woken, it sleeps for an hour with nothing armed
    first = threading.Event()
    watch.arm(Clock().monotonic() - 1.0, None, first)  # due at once: then nothing is armed
    assert first.wait(WAIT) and _asleep(watch, idle=True)
    wake = threading.Event()
    watch.arm(Clock().monotonic() - 1.0, None, wake)  # already due
    assert wake.wait(WAIT), "the timer slept through a new wait"
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT) and not watch.running


def test_a_nearer_deadline_wakes_a_timer_sleeping_towards_a_later_one():
    s = Supervisor(1)
    watch = inflight_module.Watch(Clock(), s)
    watch.TICK = 3600.0  # it sleeps towards its deadline, an hour away
    disarm = watch.arm(Clock().monotonic() + 3600.0, None, threading.Event())
    assert _asleep(watch, idle=False)
    wake = threading.Event()
    later = watch.arm(Clock().monotonic() - 1.0, None, wake)
    assert wake.wait(WAIT), "the timer slept past a nearer deadline"
    disarm()
    later()
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT) and not watch.running


def test_a_timer_whose_clock_raises_can_start_again():
    failed = threading.Event()

    class FailsOnce(VirtualClock):
        def monotonic(self):
            if threading.current_thread().name == "cendat-timer" and not failed.is_set():
                failed.set()
                raise OSError("the clock cannot be read")
            return super().monotonic()

    clock = FailsOnce()
    s = Supervisor(1)
    watch = inflight_module.Watch(clock, s)
    first = threading.Event()
    disarm = watch.arm(100.0, None, first)
    assert failed.wait(WAIT)
    assert s.wait_until(lambda state, acts: not acts, WAIT)
    assert _until(lambda: not watch.running)
    clock.advance(1.0)
    wake = threading.Event()
    watch.arm(0.5, None, wake)  # past due: a new timer notices it
    assert wake.wait(WAIT) and not first.is_set()
    disarm()
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT) and not watch.running


def test_the_key_never_reaches_the_late_log_of_a_send(make, monkeypatch, caplog):
    """The certain late line names the send and the exception's class only."""
    case = county_case(THREE)
    clock = VirtualClock()
    e = make(case, clock=clock)
    entered, go = threading.Event(), threading.Event()
    real_send = e.transport.send

    def late(request, context):
        if request.endpoint == "data" and not entered.is_set():
            entered.set()
            go.wait(WAIT)
            raise ValueError(f"the service said {TEST_KEY}")
        return real_send(request, context)

    monkeypatch.setattr(e.transport, "send", late)
    caplog.set_level(logging.DEBUG, logger="cendat.engine")
    run = e.start(case.query, settings=DEADLINE)
    try:
        assert entered.wait(WAIT)
        clock.advance(30.0)
        assert ended(run).state == RunState.COMPLETED
    finally:
        go.set()
    assert _no_sends(e)
    told = [r for r in caplog.records if "stopped waiting" in r.getMessage()]
    assert len(told) == 1 and "ValueError" in told[0].getMessage()
    assert TEST_KEY not in caplog.text and not Credential(TEST_KEY).occurs_in(caplog.text)
    assert e.close(WAIT) == ()


# --------------------------------------------------------------------------
# What the run is told when a send cannot be handed over; a clock that raises
# --------------------------------------------------------------------------


def _held_start(after):
    """A thread class whose start() of a send's thread raises an
    interruption once ``after()`` holds (the thread is up and has taken the
    send)."""
    real_thread = threading.Thread

    class Interrupted(real_thread):
        def start(self):
            super().start()
            if self.name.startswith("cendat-send-"):
                assert after()
                raise Interrupt()

    return Interrupted


def test_the_error_of_a_send_that_could_not_be_started_says_nothing_was_sent(monkeypatch):
    clock = VirtualClock()
    s, token = _bare()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
    real_thread = threading.Thread

    class NoStart(real_thread):
        def start(self):
            if self.name.startswith("cendat-send-"):
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(threading, "Thread", NoStart)
    with pytest.raises(RuntimeError) as info:
        inflight_module.carry(activity, lambda: "reply", cancel=token, clock=clock, deadline=10.0, watch=watch)
    assert "nothing was sent" in str(info.value) and activity.ended and s.count("send") == 0
    monkeypatch.setattr(threading, "Thread", real_thread)
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_the_error_of_a_send_whose_start_was_interrupted_after_its_thread_took_it_says_it_may_be_on_the_wire(
        monkeypatch):
    clock = VirtualClock()
    s, token = _bare()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
    entered, go = threading.Event(), threading.Event()

    def call():
        entered.set()
        go.wait(WAIT)
        return "reply"

    monkeypatch.setattr(threading, "Thread", _held_start(lambda: entered.wait(WAIT)))
    try:
        with pytest.raises(RuntimeError) as info:
            inflight_module.carry(activity, call, cancel=token, clock=clock, deadline=10.0, watch=watch)
        text = str(info.value)
        assert "may be on the wire" in text and "nothing was sent" not in text
        # It keeps its place until it returns.
        assert activity.lingering and not activity.ended and s.count("send") == 1
    finally:
        go.set()
    assert s.wait_until(lambda state, acts: activity not in acts, WAIT) and s.count("send") == 0
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_a_clock_that_raises_while_the_run_waits_gives_the_send_up_first():
    failed, entered = threading.Event(), threading.Event()

    class FailsForTheRun(VirtualClock):
        run_thread = threading.current_thread()

        def monotonic(self):
            # The run's reading fails once the send is on the wire.
            if threading.current_thread() is self.run_thread and entered.is_set() and not failed.is_set():
                failed.set()
                raise OSError("the clock cannot be read")
            return super().monotonic()

    clock = FailsForTheRun()
    s, token = _bare()
    watch = inflight_module.Watch(clock, s)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
    go, told = threading.Event(), []

    def call():
        entered.set()
        go.wait(WAIT)
        return "reply"

    try:
        with pytest.raises(OSError):
            inflight_module.carry(activity, call, cancel=token, clock=clock, deadline=10.0, watch=watch,
                                  late=told.append)
        # Given up first: it lingers, holding its place, until it returns.
        assert activity.lingering and not activity.ended and s.count("send") == 1
    finally:
        go.set()
    assert s.wait_until(lambda state, acts: activity not in acts, WAIT)
    assert told == [None] and s.count("send") == 0  # its end is told, once
    watch.stop_when_idle()
    assert s.wait_until(lambda state, acts: not acts, WAIT)
