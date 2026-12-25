"""An attempt's lifecycle from its reservation to its end, who owns each
activity at every step, and what ``close()`` and ``Run.cancel()`` promise.

* An attempt the run has given up never becomes a request, wherever its
  thread was when it was given up; the transport is given the attempt's own
  cancel and the time that is left of its deadline.
* Reply against cancel is one observation, recorded with the completion;
  a recorded outcome is never overridden.
* Whoever registers an activity owns it until another has provably taken
  it: a failure at any step between admission and hand-over leaves nothing
  registered and gives back every place.
* ``closed`` means that nothing of the engine is running; ``close()`` keeps
  its time for everything the engine controls; closers do not wait for
  each other.
* A retry's lease travels with its run; ``Run.cancel()`` never blocks.

Order is fixed with gates, events and the virtual clock; every wait has an
outer limit, so a wrong ordering fails in seconds instead of hanging.
"""

import threading
import types

import pytest
import requests

from cendat.contracts import CendatError, EngineSettings, RunSettings, RunState
from cendat.engine import CancelToken
from cendat.engine import clock as clock_module
from cendat.engine import core as core_module
from cendat.engine import inflight as inflight_module
from cendat.engine import supervisor as supervisor_module
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.http import HttpTransport
from cendat.engine.inflight import Wire
from cendat.engine.supervisor import Supervisor
from cendat.testing import Gate, ReferenceEngine, Scenario, Stall, county_case
from cendat.testing.scenario_transport import ABANDONED, ScenarioTransport

from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name

#: Late thread entry and cleanup, when CENDAT_TEST_DELAY_THREADS is set.
pytestmark = pytest.mark.usefixtures("delayed_threads")

THREE = {"01": ["001"], "10": ["001"], "44": ["001"]}
ONE = {"10": ["001"]}
#: The outer limit on a wait for something that must happen.
WAIT = 10.0
CLOCKS = ["virtual", "real"]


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


def _no_sends(e, timeout=WAIT):
    return e.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), timeout)


def _empty(e, timeout=WAIT):
    return e.supervisor.wait_until(lambda state, acts: not acts, timeout)


def _lingering_here(e, timeout=WAIT):
    """Wait until the send carried by the calling thread has been given up
    by its run (it is marked lingering)."""
    me = threading.current_thread()
    return e.supervisor.wait_until(lambda state, acts: any(a.thread is me and a.lingering for a in acts), timeout)


def _is_first_data_send(name):
    return name.startswith("cendat-send-") and "-metadata-" not in name and name.endswith("-1")


class Checking(ScenarioTransport):
    """The scenario's transport, which looks at its send's cancel when the
    send enters it and then sends nothing (as a real transport's last look
    before the wire does). ``sent`` holds ``(endpoint, attempt)`` for every
    request that went on, ``refused`` those it refused; ``pause(request,
    context)``, when set, runs first: a send held between its claim and
    the transport's look."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.sent, self.refused = [], []
        self.pause = None

    def send(self, request, context):
        if self.pause is not None:
            self.pause(request, context)
        if context.cancelled:
            self._local.note = None
            self.refused.append((request.endpoint, context.trace.attempt))
            return ABANDONED
        self.sent.append((request.endpoint, context.trace.attempt))
        return super().send(request, context)


def _engine(make, case, which, **kw):
    clock = VirtualClock() if which == "virtual" else Clock()
    transport = Checking(wire=Wire(), clock=clock)
    return make(case, clock=clock, transport=transport, **kw), clock, transport


def _settings(which):
    # On the real clock the deadline passes by itself; every wait below is
    # for an observed state, so the length only has to be positive.
    return RunSettings(timeout=1.0, deadline=1.0) if which == "virtual" else RunSettings(timeout=0.2, deadline=0.2)


# --------------------------------------------------------------------------
# An attempt given up never becomes a request, wherever its thread was
# --------------------------------------------------------------------------


@pytest.mark.parametrize("which", CLOCKS)
def test_an_attempt_given_up_before_its_thread_claimed_it_is_never_sent(make, monkeypatch, which):
    case = county_case(ONE)
    e, clock, transport = _engine(make, case, which)
    held, go = threading.Event(), threading.Event()
    real_thread = threading.Thread

    class HeldBeforeItsClaim(real_thread):
        def run(self):
            if _is_first_data_send(self.name):
                held.set()
                go.wait(WAIT)
            super().run()

    monkeypatch.setattr(threading, "Thread", HeldBeforeItsClaim)
    run = e.start(case.query, settings=_settings(which))
    try:
        assert held.wait(WAIT)
        if which == "virtual":
            clock.advance(30.0)
        # The run gives the first attempt up, then retries it.
        assert e.supervisor.wait_until(lambda state, acts: any(a.lingering for a in acts), WAIT)
    finally:
        go.set()
    assert ended(run).state.terminal and _no_sends(e)
    assert ("data", 1) not in transport.sent
    assert e.close(WAIT) == ()


@pytest.mark.parametrize("which", CLOCKS)
def test_an_attempt_given_up_just_after_its_claim_is_refused_at_the_transports_last_look(make, which):
    case = county_case(ONE)
    e, clock, transport = _engine(make, case, which)
    paused = []

    def pause(request, context):
        # The first data attempt has been claimed and is about to enter the
        # transport; its run gives it up at its deadline meanwhile.
        if request.endpoint == "data" and context.trace.attempt == 1 and not paused:
            paused.append(1)
            if which == "virtual":
                clock.advance(30.0)
            assert _lingering_here(e), "the run never gave the attempt up"

    transport.pause = pause
    run = e.start(case.query, settings=_settings(which))
    assert ended(run).state.terminal and _no_sends(e)
    assert paused and ("data", 1) in transport.refused
    assert ("data", 1) not in transport.sent
    assert e.close(WAIT) == ()


@pytest.mark.parametrize("which", CLOCKS)
@pytest.mark.parametrize("where", ["thread-start", "timer-arm"])
def test_an_attempt_whose_start_is_paused_while_the_engine_closes_is_never_sent(make, monkeypatch, which, where):
    case = county_case(ONE)
    e, clock, transport = _engine(make, case, which)
    paused, go = threading.Event(), threading.Event()
    real_thread = threading.Thread

    class Paused(real_thread):
        def run(self):
            if _is_first_data_send(self.name) and where == "thread-start":
                go.wait(WAIT)  # the thread is up but has not taken its send
            super().run()

        def start(self):
            super().start()
            if _is_first_data_send(self.name) and where == "thread-start":
                paused.set()
                go.wait(WAIT)

    monkeypatch.setattr(threading, "Thread", Paused)
    arms = []
    real_arm = clock_module.Timers.arm

    def arm(self, *a, **kw):
        disarm = real_arm(self, *a, **kw)
        if where == "timer-arm" and threading.current_thread().name.startswith("cendat-run-"):
            arms.append(1)
            if len(arms) == 2:  # the first data send's (the metadata's came first)
                paused.set()
                go.wait(WAIT)
        return disarm

    monkeypatch.setattr(clock_module.Timers, "arm", arm)
    run = e.start(case.query, settings=_settings(which))
    closer = []
    try:
        assert paused.wait(WAIT)
        t = threading.Thread(target=lambda: closer.append(e.close(WAIT)))
        t.start()
        # Admission stops before close sets the flag this send observes.
        assert run._core.cancel.wait(WAIT)
    finally:
        go.set()
    t.join(WAIT)
    assert closer == [()] and ended(run).state == RunState.CANCELLED
    assert ("data", 1) not in transport.sent


@pytest.mark.parametrize("which", CLOCKS)
def test_a_send_past_its_deadline_never_reaches_the_http_adapter(key, which):
    """Through the real HTTP transport over an in-memory adapter: the send's
    thread is delayed past the run's 50 ms deadline before it dispatches."""

    class Adapter(requests.adapters.BaseAdapter):
        def __init__(self):
            super().__init__()
            self.seen = []

        def send(self, request, **kw):
            self.seen.append(threading.current_thread().name)
            raise requests.ConnectionError("no network in this test")

        def close(self):
            pass

    clock = VirtualClock() if which == "virtual" else Clock()
    adapter = Adapter()
    delayed = []

    class Delayed(ReferenceEngine):
        def _send_observer(self, query):
            engine = self

            def observe(*what):
                # The send's thread is slow on its way to the transport.
                if not delayed:
                    delayed.append(1)
                    if which == "virtual":
                        clock.advance(0.1)
                    assert _lingering_here(engine), "the run never gave the send up"

            return observe

    case = county_case(ONE)
    transport = HttpTransport(clock=clock, adapter=lambda origin: adapter)
    e = Delayed(Scenario(case), key, transport=transport, clock=clock)
    try:
        run = e.start(case.query, settings=RunSettings(timeout=0.05, deadline=0.05, retries=0))
        assert ended(run).state == RunState.FAILED and _no_sends(e)
        assert delayed and adapter.seen == []
        assert e.close(WAIT) == ()
    finally:
        e.close()
        transport.close()


def test_the_transport_is_given_the_time_left_and_the_attempts_own_cancel(key):
    case = county_case(ONE)
    clock = VirtualClock()
    seen = []

    class Recording(Checking):
        def send(self, request, context):
            if request.endpoint == "data":
                seen.append((context.deadline, context.timeout, context.cancel))
            return super().send(request, context)

    class Slow(ReferenceEngine):
        def _send_observer(self, query):
            note = super()._send_observer(query)

            def observe(kind, *rest):
                note(kind, *rest)
                if kind == "data":
                    clock.advance(0.4)  # 0.4 s of the attempt's time passes before it is dispatched

            return observe

    e = Slow(Scenario(case), key, transport=Recording(wire=Wire(), clock=clock), clock=clock)
    try:
        run = ended(e.start(case.query, settings=RunSettings(timeout=1.0, deadline=1.0)))
        assert run.state == RunState.COMPLETED
        ((deadline, timeout, cancel),) = seen
        assert deadline == pytest.approx(0.6) and timeout == pytest.approx(0.6)
        assert cancel is not run._core.cancel and not cancel.cancelled
        assert _no_sends(e) and e.close(WAIT) == ()
    finally:
        e.close()


def test_a_preview_interrupted_in_its_wait_gives_its_attempt_up(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    entries = []
    real_send = e.transport.send

    def counted(request, context):
        entries.append(request.endpoint)
        return real_send(request, context)

    monkeypatch.setattr(e.transport, "send", counted)
    held, go = threading.Event(), threading.Event()
    real_thread = threading.Thread

    class HeldBeforeItsClaim(real_thread):
        def run(self):
            if self.name.startswith("cendat-send-") and not held.is_set():
                held.set()
                go.wait(WAIT)
            super().run()

    monkeypatch.setattr(threading, "Thread", HeldBeforeItsClaim)
    caller = threading.current_thread()
    interrupted = []

    class Interrupting(threading.Event):
        def wait(self, timeout=None):
            if threading.current_thread() is caller and not interrupted:
                interrupted.append(1)
                raise Interrupt()
            return super().wait(timeout)

    proxy = types.SimpleNamespace(**{k: getattr(threading, k) for k in dir(threading) if not k.startswith("__")})
    proxy.Event = Interrupting
    monkeypatch.setattr(inflight_module, "threading", proxy)
    try:
        with pytest.raises(Interrupt):
            e.plan(case.query)
        assert interrupted and held.wait(WAIT)
    finally:
        go.set()
    assert _no_sends(e)
    assert entries == [], "the preview's given-up attempt was sent"
    assert e.close(WAIT) == ()


# --------------------------------------------------------------------------
# Reply against cancel: one observation, recorded with the completion
# --------------------------------------------------------------------------


class _HeldDecision(VirtualClock):
    """A virtual clock that holds the run's reading (its thread is
    ``run_thread``) at a gate once ``hold`` is set, until ``go`` is set."""

    def __init__(self):
        super().__init__()
        self.run_thread = threading.current_thread()
        self.hold, self.held, self.go = threading.Event(), threading.Event(), threading.Event()

    def monotonic(self):
        if threading.current_thread() is self.run_thread and self.hold.is_set() and not self.go.is_set():
            self.held.set()
            self.go.wait(WAIT)
        return super().monotonic()


def _bare(limit=4):
    s = Supervisor(limit)
    return s, CancelToken()


def test_a_reply_recorded_in_time_is_not_overridden_by_a_later_cancel():
    clock = _HeldDecision()
    s, token = _bare()
    timers = s.timers(clock)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)

    def call():
        clock.hold.set()  # the run's next reading is held
        assert clock.held.wait(WAIT)
        return "reply"

    def later():
        # The reply was recorded (the send has ended); then the run is
        # cancelled and the clock passes the deadline, before the run decides.
        assert s.wait_until(lambda state, acts: activity not in acts, WAIT)
        token.cancel()
        clock.advance(30.0)
        clock.go.set()

    t = threading.Thread(target=later)
    t.start()
    try:
        assert inflight_module.send_one(activity, call, cancel=token, timers=timers, deadline=1.0) == ("reply", "reply")
    finally:
        clock.go.set()
        t.join(WAIT)
    timers.close()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_a_completion_whose_moment_cannot_be_read_takes_the_runs_reading():
    returning = threading.Event()

    class Unreadable(VirtualClock):
        def monotonic(self):
            if returning.is_set() and threading.current_thread().name.startswith("cendat-send-"):
                raise OSError("the clock cannot be read")
            return super().monotonic()

    clock = Unreadable()
    s, token = _bare()
    timers = s.timers(clock)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)

    def call():
        clock.advance(5.0)  # it returns after its 1-second deadline ...
        returning.set()  # ... and the moment it completed cannot be read
        return "late"

    assert inflight_module.send_one(activity, call, cancel=token, timers=timers, deadline=1.0) == ("deadline", None)
    timers.close()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


@pytest.mark.parametrize("step", ["subscribed", "armed"])
def test_a_subscription_or_an_arming_that_fails_after_it_took_effect_is_undone(monkeypatch, step):
    clock = VirtualClock()
    s, token = _bare()
    timers = s.timers(clock)
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)
    sent = []
    if step == "subscribed":
        real = CancelToken.on_cancel

        def on_cancel(self, callback):
            real(self, callback)
            raise MemoryError()

        monkeypatch.setattr(CancelToken, "on_cancel", on_cancel)
    else:
        real = clock_module.Timers.arm

        def arm(self, *a, **kw):
            real(self, *a, **kw)
            raise MemoryError()

        monkeypatch.setattr(clock_module.Timers, "arm", arm)
    with pytest.raises(RuntimeError) as info:
        inflight_module.send_one(activity, lambda: sent.append(1), cancel=token, timers=timers, deadline=10.0)
    assert "nothing was sent" in str(info.value) and activity.ended and s.count("send") == 0 and sent == []
    # Nothing of the attempt is left subscribed to the run's token or armed
    # on the timer.
    assert token._callbacks == [] and timers.entries() == ()
    timers.close()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


# --------------------------------------------------------------------------
# Whoever registers an activity owns it until another has taken it
# --------------------------------------------------------------------------


def _raising(kind):
    if kind == "error":
        return RuntimeError("injected")
    if kind == "memory":
        return MemoryError()
    return Interrupt()


def _on_run_thread():
    return threading.current_thread().name.startswith("cendat-run-")


class _Once:
    def __init__(self, kind, when=lambda: True):
        self.kind, self.when, self.fired = kind, when, False

    def __call__(self):
        if not self.fired and self.when():
            self.fired = True
            raise _raising(self.kind)


def _inject(monkeypatch, e, point, fire):
    """Make the collaborator that ``point`` names fail once, by ``fire()``."""
    from cendat.engine import attempts as attempts_module
    from cendat.engine import credential as credential_module
    from cendat.engine.dispatch import EventDispatcher

    def after(real):
        def wrapper(*a, **kw):
            out = real(*a, **kw)
            fire()
            return out
        return wrapper

    def before(real):
        def wrapper(*a, **kw):
            fire()
            return real(*a, **kw)
        return wrapper

    if point == "send: making the call":
        monkeypatch.setattr(attempts_module, "_Call", before(attempts_module._Call))
    elif point == "send: the attempt's cancel":
        monkeypatch.setattr(attempts_module, "AttemptCancel", before(attempts_module.AttemptCancel))
    elif point == "send: holding the key":
        real = e._redactor.hold
        monkeypatch.setattr(e._redactor, "hold", lambda c: (fire() if _on_run_thread() else None) or real(c))
    elif point == "send: the attempt's record":
        monkeypatch.setattr(inflight_module, "_Attempt", before(inflight_module._Attempt))
    elif point == "send: subscribed":
        monkeypatch.setattr(credential_module.CancelToken, "on_cancel", after(credential_module.CancelToken.on_cancel))
    elif point == "send: armed":
        monkeypatch.setattr(clock_module.Timers, "arm", after(clock_module.Timers.arm))
    elif point == "register: inserted":
        class Raising(dict):
            def __setitem__(self, k, v):
                super().__setitem__(k, v)
                fire()

        e.supervisor._register = Raising(e.supervisor._register)
    elif point == "register: counted":
        monkeypatch.setattr(supervisor_module, "max", lambda *a: fire() or max(*a), raising=False)
    elif point == "run: delivery hooks":
        monkeypatch.setattr(EventDispatcher, "on_exit", after(EventDispatcher.on_exit))
    elif point == "run: hand-over":
        monkeypatch.setattr(core_module, "Handoff", before(core_module.Handoff))
    elif point == "preview: running":
        real = supervisor_module.Activity.running
        monkeypatch.setattr(supervisor_module.Activity, "running",
                            lambda self: (fire() if self.kind == "preview" else None) or real(self))
    else:  # pragma: no cover - a point this test does not know
        raise AssertionError(point)


SEND_POINTS = ["send: making the call", "send: the attempt's cancel", "send: holding the key", "send: the attempt's record",
               "send: subscribed", "send: armed", "register: inserted", "register: counted"]
LAUNCH_POINTS = ["run: delivery hooks", "run: hand-over"]


@pytest.mark.parametrize("kind", ["error", "memory", "interrupt"])
@pytest.mark.parametrize("point", SEND_POINTS + LAUNCH_POINTS + ["preview: running"])
def test_a_failure_at_any_step_before_the_hand_over_leaves_nothing_registered(make, monkeypatch, point, kind):
    case = county_case(THREE)
    e = make(case, settings=EngineSettings(max_in_flight=1))
    when = _on_run_thread if point.startswith(("send", "register")) else (lambda: True)
    fire = _Once(kind, when)
    _inject(monkeypatch, e, point, fire)
    try:
        if point.startswith("preview"):
            e.plan(case.query, on_event=lambda event: None)
        else:
            run = e.start(case.query, on_event=lambda event: None)
            assert ended(run).state.terminal
    except (CendatError, RuntimeError, MemoryError, Interrupt):
        pass
    assert fire.fired, "the failure was never met"
    # Nothing it registered stays; the place under the limit came back.
    assert _empty(e), [repr(a) for a in e.supervisor.snapshot()]
    assert e.in_flight() == 0 and e.supervisor.count("send") == 0
    monkeypatch.undo()
    # Under a limit of one, the next send is admitted.
    assert ended(e.start(case.query)).state == RunState.COMPLETED
    assert _no_sends(e) and e.close(WAIT) == ()


@pytest.mark.parametrize("kind", ["error", "memory", "interrupt"])
def test_a_timer_whose_hand_over_cannot_be_made_is_not_running_and_a_later_alarm_fires(monkeypatch, kind):
    s = Supervisor(1)
    timers = s.timers(Clock())
    fire = _Once(kind)
    real = clock_module.Handoff

    def handoff():
        fire()
        return real()

    monkeypatch.setattr(clock_module, "Handoff", handoff)
    first = threading.Event()
    disarm = timers.arm(Clock().monotonic() + 3600.0, first)
    assert fire.fired and not timers.running and s.snapshot() == ()
    disarm.drop()
    wake = threading.Event()
    timers.arm(Clock().monotonic() - 1.0, wake)  # due: a new timer notices it
    assert wake.wait(WAIT)
    timers.close()
    assert s.wait_until(lambda state, acts: not acts, WAIT) and not timers.running


@pytest.mark.parametrize("kind", ["error", "memory", "interrupt"])
def test_a_cancel_helper_whose_hand_over_cannot_be_made_leaves_close_truthful(make, monkeypatch, kind):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    run._core.cancel.on_cancel(lambda: None)  # something for the helper to run
    assert gate.wait_entered(WAIT)
    fire = _Once(kind)
    real = core_module.Handoff

    def handoff():
        fire()
        return real()

    monkeypatch.setattr(core_module, "Handoff", handoff)
    try:
        try:
            left = e.close(WAIT)
        except Interrupt:
            left = e.close(WAIT)
        assert fire.fired and left == ()  # the flags are set: the run ends without its callbacks
        assert ended(run).state == RunState.CANCELLED and e.supervisor.state == "closed"
    finally:
        gate.release()


def test_a_timer_whose_start_is_interrupted_after_its_thread_took_over_stays_its_threads(monkeypatch):
    s = Supervisor(1)
    timers = s.timers(Clock())
    real_thread = threading.Thread
    raised = []

    class Interrupted(real_thread):
        def start(self):
            super().start()
            if self.name == "cendat-timer":
                # Its thread has taken the timer over and is at work.
                assert s.wait_until(lambda state, acts: any(a.state == "running" for a in acts), WAIT)
                raised.append(1)
                raise Interrupt()

    monkeypatch.setattr(threading, "Thread", Interrupted)
    disarm = timers.arm(Clock().monotonic() + 3600.0, threading.Event())
    monkeypatch.setattr(threading, "Thread", real_thread)
    assert raised
    # The thread has it: the timer is still running, and still registered.
    (timer,) = s.snapshot()
    assert timer.kind == "timer" and timer.state == "running" and timers.running
    wake = threading.Event()
    later = timers.arm(Clock().monotonic() - 1.0, wake)
    assert wake.wait(WAIT)
    disarm.drop()
    later.drop()
    timers.close()
    assert s.wait_until(lambda state, acts: not acts, WAIT) and not timers.running


def test_a_cancel_helper_whose_start_is_interrupted_after_its_thread_took_over_stays_its_threads(make, monkeypatch):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    blocked, release = threading.Event(), threading.Event()

    def stuck():
        blocked.set()
        release.wait(WAIT)

    run._core.cancel.on_cancel(stuck)
    assert gate.wait_entered(WAIT)
    real_thread = threading.Thread

    class Interrupted(real_thread):
        def start(self):
            super().start()
            if self.name == "cendat-cancel-callbacks":
                assert blocked.wait(WAIT)  # its thread has taken the helper over
                raise Interrupt()

    monkeypatch.setattr(threading, "Thread", Interrupted)
    try:
        with pytest.raises(Interrupt):
            e.close(WAIT)
        monkeypatch.setattr(threading, "Thread", real_thread)
        # The helper is its thread's: still on the register, running, while
        # its callback runs (not merely a thread still returning).
        assert any(a.kind == "helper" and a.state == "running" for a in e.supervisor.snapshot())
        assert "cendat-cancel-callbacks" in e.close(0.05)
        assert e.supervisor.state == "closing"
    finally:
        release.set()
        gate.release()
    assert e.close(WAIT) == () and e.supervisor.state == "closed"


# --------------------------------------------------------------------------
# What closed means, and what close() waits for
# --------------------------------------------------------------------------


KINDS_OF_THREAD = ["cendat-run-", "cendat-events-", "cendat-send-", "cendat-timer", "cendat-cancel-callbacks"]


def _started_by(e, case, prefix, gate):
    """Start what makes a thread named ``prefix...``: a run (its own thread,
    its delivery, its sends, the timer), or close() (the cancel helper,
    with something for it to run). Returns the run."""
    if prefix == "cendat-cancel-callbacks":
        case.on("data", Stall(gate), where={"state": "10"})
    try:
        run = e.start(case.query, on_event=lambda event: None)
    except Interrupt:
        (run,) = e.runs()
    if prefix == "cendat-cancel-callbacks":
        run._core.cancel.on_cancel(lambda: None)
        assert gate.wait_entered(WAIT)
        try:
            e.close(0.05)
        except Interrupt:
            pass
    return run


@pytest.mark.parametrize("prefix", KINDS_OF_THREAD)
def test_a_thread_whose_start_fails_outright_leaves_nothing_to_name(make, monkeypatch, prefix):
    case = county_case(THREE)
    e = make(case)
    gate = Gate()
    real_thread = threading.Thread
    once = [1]

    class NoThread(real_thread):
        def start(self):
            if self.name.startswith(prefix) and once:
                once.pop()
                raise RuntimeError("can't start new thread")  # no thread was made
            super().start()

    monkeypatch.setattr(threading, "Thread", NoThread)
    try:
        run = _started_by(e, case, prefix, gate)
        assert ended(run).state.terminal and not once
    finally:
        gate.release()
    assert e.close(WAIT) == () and e.supervisor.state == "closed" and e.supervisor.lives() == ()


@pytest.mark.parametrize("prefix", KINDS_OF_THREAD)
def test_a_thread_withdrawn_by_its_starter_is_named_until_it_returns(make, monkeypatch, prefix):
    case = county_case(THREE)
    e = make(case)
    gate = Gate()
    up, go = threading.Event(), threading.Event()
    held = []
    real_thread = threading.Thread

    class Withdrawn(real_thread):
        def run(self):
            if self in held:
                up.set()
                go.wait(WAIT)  # up, but it has not taken its activity over
            super().run()

        def start(self):
            if not self.name.startswith(prefix) or held:
                return super().start()
            held.append(self)
            super().start()
            assert up.wait(WAIT)
            raise Interrupt()  # the starter takes the activity back

    monkeypatch.setattr(threading, "Thread", Withdrawn)
    try:
        run = _started_by(e, case, prefix, gate)
        assert up.wait(WAIT) and held
        gate.release()
        assert ended(run).state.terminal
        # Its activity has ended (or was never taken), but its thread is
        # alive: close() names it, and the engine is closing.
        left = e.close(0.05)
        assert held[0].name in left and e.supervisor.state == "closing"
    finally:
        go.set()
        gate.release()
    # Once it has returned, nothing is left.
    assert e.close(WAIT) == () and e.supervisor.state == "closed" and e.supervisor.lives() == ()


def test_close_joins_a_returning_thread_for_the_time_it_has_left(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    returning, go = threading.Event(), threading.Event()
    held = []
    real_end = supervisor_module.Activity.end

    def end(self):
        real_end(self)
        if self.kind == "run" and self.thread is threading.current_thread() and not held:
            held.append(self.thread)
            returning.set()
            go.wait(WAIT)  # its last act is done; it returns once let go

    monkeypatch.setattr(supervisor_module.Activity, "end", end)
    run = e.start(case.query)
    assert returning.wait(WAIT) and ended(run).state == RunState.COMPLETED
    assert _empty(e)
    joins = []
    thread = held[0]
    real_join = supervisor_module.ThreadLife.join

    def join(self, timeout):
        if self.thread is thread:
            joins.append(timeout)
            go.set()  # it returns now; close() waits for it with the time it has
        return real_join(self, timeout)

    monkeypatch.setattr(supervisor_module.ThreadLife, "join", join)
    try:
        assert e.close(WAIT) == () and e.supervisor.state == "closed"
    finally:
        go.set()
    assert joins and joins[0] > WAIT / 2


def test_close_is_not_held_up_by_a_slow_diagnostic_predicate(make):
    case = county_case(THREE)
    e = make(case)
    inside, release = threading.Event(), threading.Event()

    def slow(state, acts):
        inside.set()
        release.wait(WAIT * 6)  # far longer than the closer is waited for below
        return True

    waiter = threading.Thread(target=lambda: e.supervisor.wait_until(slow, WAIT))
    waiter.start()
    closed = []
    try:
        assert inside.wait(WAIT)
        closer = threading.Thread(target=lambda: closed.append(e.close(0.05)))
        closer.start()
        closer.join(WAIT)
        assert not closer.is_alive() and not release.is_set(), "close() waited for a caller's predicate"
        assert closed == [()]
    finally:
        release.set()
        waiter.join(WAIT * 6)


def test_two_callbacks_closing_the_engine_do_not_wait_for_each_other(make):
    case = county_case(THREE)
    e = make(case)
    both = threading.Barrier(2)
    out, done = [], [threading.Event(), threading.Event()]

    def closing(i):
        def callback(event):
            if type(event).__name__ == "RunFinished":
                both.wait(WAIT)  # both deliveries are inside their callbacks
                out.append((e.close(WAIT * 3), threading.current_thread().name))
                done[i].set()
        return callback

    runs = [e.start(case.query, on_event=closing(i)) for i in range(2)]
    assert all(d.wait(WAIT) for d in done), "a closer waited for the other"
    names = {name for _, name in out}
    for left, me in out:
        assert me not in left and set(left) <= names
    assert all(ended(r).state == RunState.COMPLETED for r in runs)
    assert e.supervisor.wait_until(lambda state, acts: state == "closed" and not acts, WAIT)


def _at_the_return_of(monkeypatch, kind, act):
    """``act(life)`` on each thread of the engine whose name begins with
    ``cendat-<kind>``, once its activity has ended and before the thread says
    that it has returned."""
    real = supervisor_module.ThreadLife.mark_returned

    def mark_returned(self):
        try:
            if self.name.startswith(f"cendat-{kind}"):
                act(self)
        finally:
            real(self)

    monkeypatch.setattr(supervisor_module.ThreadLife, "mark_returned", mark_returned)


def _joined(monkeypatch, on_join=lambda life: None):
    """Every join of an engine's thread by a closer: ``(who, name)``."""
    out = []
    real = supervisor_module.ThreadLife.join

    def join(self, timeout):
        out.append((threading.current_thread().name, self.name))
        on_join(self)
        return real(self, timeout)

    monkeypatch.setattr(supervisor_module.ThreadLife, "join", join)
    return out


def _close_in_a_previews_callback(e, case, timeout):
    """What ``close(timeout)`` reports, called from a preview's callback: the
    preview waits for that callback, so it is named and not waited for."""
    out = []

    def callback(event):
        if type(event).__name__ == "PlanReady":
            out.append(e.close(timeout))

    e.plan(case.query, on_event=callback)
    (left,) = out
    return left


def test_a_close_that_names_what_it_does_not_wait_for_still_joins_a_returning_thread(make, monkeypatch):
    """The timer's thread has ended its activity and returns once it is waited
    for: with time left, close() waits, and does not name it."""
    e = make(case := county_case(THREE))
    go, held = threading.Event(), []

    def returning(life):
        held.append(life.name)
        assert go.wait(WAIT)

    _at_the_return_of(monkeypatch, "timer", returning)
    joins = _joined(monkeypatch, lambda life: go.set() if life.name == "cendat-timer" else None)
    try:
        left = _close_in_a_previews_callback(e, case, WAIT * 3)
    finally:
        go.set()
    assert held and "cendat-timer" in [name for _, name in joins]
    assert len(left) == 1 and left[0].startswith("cendat-plan-")


def test_a_returning_thread_that_waits_for_its_closer_is_named_when_the_time_is_up(make, monkeypatch):
    e = make(case := county_case(THREE))
    closed, held = threading.Event(), []

    def returning(life):
        held.append(life.name)
        assert closed.wait(WAIT)  # until the close that would join it is over

    _at_the_return_of(monkeypatch, "timer", returning)
    try:
        left = _close_in_a_previews_callback(e, case, 0.2)
        assert not closed.is_set()
    finally:
        closed.set()
    assert held == ["cendat-timer"] and "cendat-timer" in left and any(n.startswith("cendat-plan-") for n in left)
    assert e.close(WAIT) == () and e.supervisor.state == "closed"


def test_a_thread_that_closes_the_engine_as_it_returns_does_not_join_itself(make, monkeypatch):
    e = make(case := county_case(THREE))
    out, done = [], threading.Event()

    def returning(life):
        try:
            out.append(e.close(WAIT * 3))
        except BaseException as exc:  # noqa: BLE001 - what the test looks for
            out.append(exc)
        done.set()

    _at_the_return_of(monkeypatch, "events", returning)
    joins = _joined(monkeypatch)
    run = e.start(case.query, on_event=lambda event: None)
    assert done.wait(WAIT) and out == [()]
    assert all(who != name for who, name in joins)
    assert ended(run).state == RunState.COMPLETED and e.close(WAIT) == ()


def test_two_returning_threads_that_close_the_engine_do_not_join_each_other(make, monkeypatch):
    """Neither is on the register any more, and each is closing: each names
    the other if it is still there, where a join would last until the time
    was up."""
    e = make(case := county_case(THREE))
    both = threading.Barrier(2)
    out, done, real_wait = {}, [], supervisor_module.Supervisor.wait_empty

    def wait_empty(self, *args):
        left = real_wait(self, *args)
        if threading.current_thread().name.startswith("cendat-events-"):
            both.wait(WAIT)  # both are closing, and nothing is registered
        return left

    def returning(life):
        try:
            out[life.name] = e.close(1.0)
        finally:
            done.append(life.name)

    monkeypatch.setattr(supervisor_module.Supervisor, "wait_empty", wait_empty)
    _at_the_return_of(monkeypatch, "events", returning)
    stuck = []  # joins of a thread still inside its own close(): it may be joining this one
    _joined(monkeypatch, lambda life: stuck.append(life.name) if life.thread in e.supervisor._closers else None)
    ready = threading.Barrier(2)

    def callback(event):
        if type(event).__name__ == "RunFinished":
            ready.wait(WAIT)

    runs = [e.start(case.query, on_event=callback) for _ in range(2)]
    assert all(ended(r).state == RunState.COMPLETED for r in runs)
    assert e.supervisor.wait_until(lambda state, acts: len(done) == 2, WAIT * 3)
    assert len(out) == 2
    for me, left in out.items():
        (other,) = set(out) - {me}
        assert set(left) <= {other}
    assert stuck == []
    assert e.close(WAIT) == ()


# --------------------------------------------------------------------------
# A retry's lease travels with its run
# --------------------------------------------------------------------------


def test_a_retry_whose_start_is_interrupted_after_its_thread_took_over_keeps_its_lease(make, monkeypatch):
    from cendat.engine import driver as driver_module
    from cendat.testing import Retryable

    case = county_case(THREE)
    e = make(case)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    parent = e.start(case.query).result(timeout=WAIT)
    assert not parent.complete
    taken, go = threading.Event(), threading.Event()
    real_run = driver_module._Driver.run

    def run(self):
        taken.set()
        go.wait(WAIT)  # taken over; nothing done yet
        return real_run(self)

    monkeypatch.setattr(driver_module._Driver, "run", run)
    real_thread = threading.Thread

    class Interrupted(real_thread):
        def start(self):
            super().start()
            if self.name.startswith("cendat-run-"):
                assert taken.wait(WAIT)
                raise Interrupt()

    monkeypatch.setattr(threading, "Thread", Interrupted)
    try:
        with pytest.raises(Interrupt):
            e.retry(parent)
        monkeypatch.setattr(threading, "Thread", real_thread)
        assert parent._leases == 1  # the run's, not the interrupted caller's to release
        parent.close()
    finally:
        go.set()
    (retry,) = [r for r in e.runs() if r.parent_run_id == parent.run_id]
    assert ended(retry).state in (RunState.COMPLETED, RunState.INCOMPLETE)
    assert parent._leases == 0 and e.close(WAIT) == ()


# --------------------------------------------------------------------------
# Run.cancel() never blocks
# --------------------------------------------------------------------------


def test_run_cancel_returns_at_once_and_its_heavier_callbacks_run_on_the_helper(make):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    blocked, release = threading.Event(), threading.Event()

    def stuck():
        blocked.set()
        release.wait(WAIT)

    run._core.cancel.on_cancel(stuck)
    try:
        assert gate.wait_entered(WAIT)
        canceller = threading.Thread(target=run.cancel)
        canceller.start()
        canceller.join(WAIT)
        assert not canceller.is_alive(), "Run.cancel() waited for a callback"
        assert ended(run).state == RunState.CANCELLED
        assert blocked.wait(WAIT) and not release.is_set()  # it ran elsewhere, and still runs
        assert "cendat-cancel-callbacks" in e.close(0.05)
    finally:
        release.set()
        gate.release()
    assert e.close(WAIT) == () and e.supervisor.state == "closed"


# --------------------------------------------------------------------------
# No wait of the engine needs a tick to make progress
# --------------------------------------------------------------------------


@pytest.fixture
def no_ticks(monkeypatch):
    """Every periodic look of the engine an hour away: a wait that
    completes within the outer limit below was woken by its change."""
    monkeypatch.setattr(Supervisor, "TICK", 3600.0)
    monkeypatch.setattr(inflight_module, "_RECHECK", 3600.0)
    monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)


def _waiting_for_a_place(e):
    """Set once a send of ``e`` was not granted its place at once."""
    waiting = threading.Event()
    grants = e.supervisor.grants
    real = grants.ask

    def ask(*args):
        waiter = real(*args)
        if waiter.state == "waiting":
            waiting.set()
        return waiter

    grants.ask = ask
    return waiting


@pytest.mark.parametrize("by", ["the place coming free", "the run's cancel", "close() beginning"])
def test_a_send_waiting_for_a_place_is_woken_by_the_change_itself(make, no_ticks, by):
    a, b = county_case({"10": ["001"]}, name="a"), county_case({"44": ["001"]}, name="b")
    gate = Gate("a")
    a.on("data", Stall(gate, ignore_cancel=True))
    e = make(a, b, settings=EngineSettings(max_in_flight=1))
    waiting = _waiting_for_a_place(e)
    ra = e.start(a.query)
    try:
        assert gate.wait_entered(WAIT)
        rb = e.start(b.query)
        assert waiting.wait(WAIT)  # run b's send waits for the one place
        closer = None
        if by == "the place coming free":
            gate.release()
        elif by == "the run's cancel":
            rb.cancel()
        else:
            closer = threading.Thread(target=e.close, args=(0.05,))
            closer.start()
        assert ended(rb).state == (RunState.COMPLETED if by == "the place coming free" else RunState.CANCELLED)
        if closer is not None:
            closer.join(WAIT)
    finally:
        gate.release()
    assert ended(ra).state.terminal and e.close(WAIT) == ()


def test_a_closer_waiting_for_the_register_is_woken_when_it_empties(make, no_ticks):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate, ignore_cancel=True), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    out = []
    try:
        assert gate.wait_entered(WAIT)
        closer = threading.Thread(target=lambda: out.append(e.close(WAIT * 30)))
        closer.start()
        assert e.supervisor.wait_until(lambda state, acts: state == "closing" and [a.kind for a in acts] == ["send"], WAIT)
    finally:
        gate.release()
    closer.join(WAIT)
    assert not closer.is_alive() and out == [()] and ended(run).state == RunState.CANCELLED


@pytest.mark.parametrize("by", ["its reply", "the run's cancel"])
def test_a_run_waiting_for_its_attempt_is_woken_by_the_change_itself(make, no_ticks, by):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    try:
        assert gate.wait_entered(WAIT)
        if by == "its reply":
            gate.release()
        else:
            run.cancel()
        assert ended(run).state == (RunState.COMPLETED if by == "its reply" else RunState.CANCELLED)
    finally:
        gate.release()
    assert e.close(WAIT) == ()
