"""A run as a coordinator: its attempts' handoffs under a virtual clock, late
and untaken outcomes, and what is left when it stops.

Every interleaving is set up with events; every wait has its own limit and
says who held the clock back when it runs out."""

import ast
import dataclasses
import math
import threading
import weakref
from pathlib import Path

import pytest

import cendat.engine
from cendat.contracts import AttemptFinished, EngineSettings, Progress, Reply, RunSettings, RunState, WorkFinished
from cendat.engine import CancelToken, Credential
from cendat.engine import clock as clock_module
from cendat.engine import inflight
from cendat.engine import supervisor as supervisor_module
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.execute import _Execution
from cendat.engine.resolve import _Context
from cendat.engine.supervisor import Supervisor
from cendat.engine.work import _Cancelled
from cendat.testing import (
    TEST_KEY,
    Empty,
    Fault,
    Gate,
    ReferenceEngine,
    Retryable,
    Scenario,
    Stall,
    WorldHarness,
    county_case,
    wide_case,
)
from cendat.testing.catalog_kit import status
from cendat.testing.world import ACS5_2023, case_query

from .arrivals import reads_whole
from .catalog_support import Caller, catalog, path_of, until
from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name

pytestmark = pytest.mark.usefixtures("delayed_threads")

WAIT = 15
VARIABLES = path_of(ACS5_2023, "variables.json")
ONE = {"10": ["001"]}
TWO = {"10": ["001"], "44": ["001"]}
DEADLINE = RunSettings(timeout=1.0, deadline=1.0)


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    """Every periodic look an hour away: what completes here was woken by
    its change."""
    monkeypatch.setattr(inflight, "_RECHECK", 3600.0)
    if hasattr(clock_module, "Timers"):
        monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)


@pytest.fixture
def make():
    """Engines on one clock, or on the clock given; closed at the end."""
    made, shared = [], VirtualClock()

    def build(case, clock=None, **kw):
        e = ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=clock or shared, **kw)
        made.append(e)
        return e

    build.clock = shared
    yield build
    for e in made:
        e.close()


def _ended(run, clock):
    assert run.wait(WAIT), clock.held_back()
    return run


def _seen(event, clock):
    assert event.wait(WAIT), clock.held_back()


def _parked_for(clock, n, what):
    """Wait until ``n`` owners are parked for a time (``what``: part of what
    they say they wait for)."""

    def look():
        with clock._cond:
            return sum(p.state == "parked" and what in p.waits_for for p in clock._register) == n

    assert until(look, WAIT), clock.held_back()


def _nothing_left(e, clock):
    """Nothing of the engine is running, registered, armed or counted."""
    assert e.supervisor.wait_until(lambda state, acts: not [a for a in acts if a.kind != "timer"], WAIT), e.supervisor.snapshot()
    assert until(lambda: not clock._register, WAIT), clock.held_back()
    assert e._timers.entries() == () and e.redactor.count == 1


def _retried(after, name="retried"):
    case = county_case({"44": ["001"]}, name=name)
    case.on("data", Retryable(retry_after=after))
    return case


# --------------------------------------------------------------------------
# No instant in which neither the giver nor the taker is counted
# --------------------------------------------------------------------------


def _pause(monkeypatch, gap, mine, paused, go):
    """Hold the first data attempt of the run ``mine()`` in one gap."""

    def here(name):
        return mine() and name.startswith(f"cendat-send-{mine()}-w") and not paused.is_set()

    def hold():
        paused.set()
        assert go.wait(WAIT)

    if gap == "issued, its thread not begun":
        real = threading.Thread

        class Late(real):
            def run(self):
                if here(self.name):
                    hold()
                super().run()

        monkeypatch.setattr(threading, "Thread", Late)
    elif gap == "returned, not recorded":
        complete = inflight._Attempt.complete

        def late(self, outcome):
            if here(threading.current_thread().name):
                hold()
            return complete(self, outcome)

        monkeypatch.setattr(inflight._Attempt, "complete", late)
    elif gap == "recorded, not posted":
        post = inflight.Mailbox.post

        def late_post(self, generation):
            if here(threading.current_thread().name):
                hold()
            return post(self, generation)

        monkeypatch.setattr(inflight.Mailbox, "post", late_post)
    elif gap == "posted, not taken":
        decide = inflight._Attempt.decide

        def late_decide(self, now):
            if self.outcome is not None and threading.current_thread().name == f"cendat-run-{mine()}" and not paused.is_set():
                hold()
            return decide(self, now)

        monkeypatch.setattr(inflight._Attempt, "decide", late_decide)
    else:
        assert gap == "taken, its place not given back"
        end = supervisor_module.Activity.end

        def late_end(self):
            if here(self.name):
                hold()
            return end(self)

        monkeypatch.setattr(supervisor_module.Activity, "end", late_end)


GAPS = ["issued, its thread not begun", "returned, not recorded", "recorded, not posted", "posted, not taken",
        "taken, its place not given back"]


@pytest.mark.parametrize("engines", [1, 2])
@pytest.mark.parametrize("gap", GAPS)
def test_no_other_runs_wait_ends_while_an_attempt_is_between_two_hands(make, monkeypatch, gap, engines):
    clock = make.clock
    case, other = county_case(ONE, name="held"), _retried(2.0)
    if gap.startswith("taken"):
        case.on("data", Retryable(retry_after=5.0))  # its owner parks, its place still held
    if engines == 1:
        a = b = ReferenceEngine(Scenario(case, other), Credential(TEST_KEY), clock=clock)
    else:
        a, b = make(case), make(other)
    paused, go, ids = threading.Event(), threading.Event(), []
    # The run is made known to the pause before its first data send: its
    # metadata request comes first, and is held until then.
    gate = Gate("metadata")
    case.on("metadata", Stall(gate))
    _pause(monkeypatch, gap, lambda: ids[0] if ids else None, paused, go)
    try:
        first = a.start(case.query)
        ids.append(first.id)
        gate.release()
        _seen(paused, clock)
        second = b.start(other.query)
        _parked_for(clock, 2 if gap.startswith("taken") else 1, "the time")
        assert clock.monotonic() == 0.0 and not second.wait(0), clock.held_back()
        go.set()
        assert _ended(second, clock).state == _ended(first, clock).state == RunState.COMPLETED
        assert clock.monotonic() == (5.0 if gap.startswith("taken") else 2.0)
    finally:
        go.set()
        gate.release()
        a.close()


def _nth_send_ends(monkeypatch, n, paused, go):
    """Hold the thread of the ``n``-th send that ends, before its place is
    given back."""
    real, seen = supervisor_module.Activity.end, []

    def end(self):
        if self.kind == "send":
            seen.append(self.name)
            if len(seen) == n:
                paused.set()
                assert go.wait(WAIT)
        return real(self)

    monkeypatch.setattr(supervisor_module.Activity, "end", end)


def _nth_outcome_waits(monkeypatch, n, paused, go):
    """Hold the owner that looks at the ``n``-th recorded outcome, before it
    takes it."""
    real, seen = inflight._Attempt.decide, []

    def decide(self, now):
        # Count the verdict before the mailbox takes it. A look before
        # decide can miss a post that decide itself sees.
        verdict = real(self, now)
        if verdict is not None and self.outcome is not None:
            seen.append(self)
            if len(seen) == n:
                paused.set()
                assert go.wait(WAIT)
        return verdict

    monkeypatch.setattr(inflight._Attempt, "decide", decide)


@pytest.mark.parametrize("first", ["taken", "ended"])
@pytest.mark.parametrize("owner", ["a key check", "a preview", "a run"])
def test_an_owners_last_send_holds_time_back_until_its_place_can_be_used(make, monkeypatch, owner, first):
    """The owner is gone, or about to go; another run waits for the place of
    its last send; a third waits for a time. The place comes first."""
    clock = make.clock
    mine, waiting, later = county_case(ONE, name="mine"), county_case(ONE, name="waiting"), _retried(5.0)
    e = ReferenceEngine(Scenario(mine, waiting), Credential(TEST_KEY), clock=clock, settings=EngineSettings(max_in_flight=1))
    other = make(later)
    paused, go, sent_at = threading.Event(), threading.Event(), []
    n = 2 if owner == "a run" else 1  # a run's data send comes after its metadata's
    (_nth_send_ends if first == "taken" else _nth_outcome_waits)(monkeypatch, n, paused, go)
    act = {"a key check": e.check_credential, "a preview": lambda: e.plan(mine.query),
           "a run": lambda: e.start(mine.query).result(timeout=WAIT)}[owner]
    caller = Caller(act)
    try:
        caller.start()
        _seen(paused, clock)
        if first == "taken":
            assert caller.outcome()[1] is None  # it returned; its send's thread has not
        else:
            assert e.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
        third = other.start(later.query)
        _parked_for(clock, 1, "the time")
        real = e.transport.send
        monkeypatch.setattr(e.transport, "send", lambda request, context: sent_at.append(clock.monotonic()) or real(
            request, context))
        second = e.start(waiting.query)
        if first == "taken":
            _parked_for(clock, 1, "a place to send")
            assert sent_at == []
        else:
            assert _ended(second, clock).state == RunState.COMPLETED
        assert clock.monotonic() == 0.0 and not third.wait(0), clock.held_back()
        go.set()
        assert caller.outcome()[1] is None
        assert _ended(second, clock).state == _ended(third, clock).state == RunState.COMPLETED
        assert sent_at[0] == 0.0 and clock.monotonic() == 5.0
    finally:
        go.set()
        e.close()


def test_waits_of_two_runs_overlap(make):
    clock, both = make.clock, threading.Barrier(2)
    runs = []
    for after in (2.0, 7.0):
        case = _retried(after, name=f"after-{after:g}")
        e = make(case)
        real, first = e.transport.send, []

        def send(request, context, real=real, first=first):
            reply = real(request, context)
            if request.endpoint == "data" and not first:
                first.append(1)
                both.wait(WAIT)  # both runs are out at time 0
            return reply

        e.transport.send = send
        runs.append(e.start(case.query))
    assert [_ended(r, clock).state for r in runs] == [RunState.COMPLETED] * 2
    assert clock.monotonic() == 7.0 and sorted(clock.slept) == [2.0, 7.0]


def test_a_run_cancelled_in_its_wait_takes_its_time_with_it(make):
    clock, gate = make.clock, Gate("held")
    held, early, late = county_case(ONE, name="held"), _retried(2.0, "early"), _retried(7.0, "late")
    held.on("data", Stall(gate))
    h, a, b = make(held), make(early), make(late)
    try:
        holder = h.start(held.query)
        assert gate.wait_entered(WAIT)
        first, second = a.start(early.query), b.start(late.query)
        _parked_for(clock, 2, "the time")
        first.cancel()
        assert _ended(first, clock).state == RunState.CANCELLED and clock.monotonic() == 0.0
        assert first.result().coverage.work[0].attempts[0].wait_before_next == 2.0
        gate.release()
        assert _ended(second, clock).state == RunState.COMPLETED and clock.monotonic() == 7.0
        assert _ended(holder, clock).state == RunState.COMPLETED
    finally:
        gate.release()


def test_a_held_send_holds_time_back_until_the_test_moves_the_clock(make):
    clock, gate = make.clock, Gate("held")
    held, other = county_case(ONE, name="held"), _retried(5.0)
    held.on("data", Stall(gate))
    a, b = make(held), make(other)
    try:
        holder = a.start(held.query)
        assert gate.wait_entered(WAIT)
        waiting = b.start(other.query)
        _parked_for(clock, 1, "the time")
        clock.advance(4.0)
        assert not waiting.wait(0) and clock.monotonic() == 4.0
        clock.advance(1.0)
        assert _ended(waiting, clock).state == RunState.COMPLETED
        assert not holder.wait(0) and clock.monotonic() == 5.0
    finally:
        gate.release()
    assert _ended(holder, clock).state == RunState.COMPLETED


# --------------------------------------------------------------------------
# The other waits on the same clock
# --------------------------------------------------------------------------


def test_a_run_that_waits_for_a_metadata_read_lets_the_read_wait_to_try_again():
    h = WorldHarness()
    try:
        h.inject(Fault("metadata", "fail", times=1))
        run = _ended(h.engine.start(case_query("tracts")), h.clock)
        assert run.state == RunState.COMPLETED and len(h.clock.slept) == 1
        assert h.clock.monotonic() == h.clock.slept[0] > 0
    finally:
        h.close()


def test_a_catalogs_wait_does_not_move_the_clock_past_another_engines_send(make):
    clock, gate = make.clock, Gate("held")
    held = county_case(ONE, name="held")
    held.on("data", Stall(gate))
    cat, fake, _ = catalog(clock=clock)
    cat.products()
    fake.script(VARIABLES, status(503, retry_after="7"))  # longer than the send's deadline
    try:
        run = make(held).start(held.query, settings=DEADLINE)
        assert gate.wait_entered(WAIT)
        caller = Caller(cat.variables, ACS5_2023)
        caller.start()
        _parked_for(clock, 1, "its time")
        assert clock.monotonic() == 0.0
        gate.release()
        assert _ended(run, clock).state == RunState.COMPLETED
        assert [a.outcome for w in run.result().coverage.work for a in w.attempts] == ["ok"]
        value, error = caller.outcome()
        assert error is None and value and clock.monotonic() == 7.0
    finally:
        gate.release()
        cat.close(WAIT)


@pytest.mark.parametrize("held", ["its thread not begun", "its send on the wire"])
def test_a_metadata_read_holds_time_back_from_before_its_thread_begins(make, monkeypatch, held):
    clock, paused, go = make.clock, threading.Event(), threading.Event()
    cat, fake, _ = catalog(clock=clock)
    cat.products()
    real = threading.Thread

    class Late(real):
        def run(self):
            if self.name.startswith("cendat-fetch-"):
                paused.set()
                assert go.wait(WAIT)
            super().run()

    gate = None
    if held == "its thread not begun":
        monkeypatch.setattr(threading, "Thread", Late)
    else:
        gate = fake.hold(VARIABLES)
    caller = Caller(cat.variables, ACS5_2023)
    try:
        caller.start()
        assert gate.wait_entered(WAIT) if gate is not None else paused.wait(WAIT)
        case = _retried(2.0)
        run = make(case).start(case.query)
        _parked_for(clock, 1, "the time")
        assert clock.monotonic() == 0.0 and not run.wait(0), clock.held_back()
        go.set()
        if gate is not None:
            gate.release()
        assert _ended(run, clock).state == RunState.COMPLETED and clock.monotonic() == 2.0
        assert caller.outcome()[1] is None
    finally:
        go.set()
        if gate is not None:
            gate.release()
        cat.close(WAIT)


def test_a_boundary_fetchs_wait_does_not_move_the_clock_past_another_engines_send(make):
    from cendat.contracts import BoundaryRequest
    from cendat.testing.tigerweb_kit import HttpResponse

    from .test_boundary_service import measured
    from .tigerweb_support import ACS2023, ri_geoids, service

    clock, gate = make.clock, Gate("held")
    held = county_case(ONE, name="held")
    held.on("data", Stall(gate))
    svc, transport, _ = service(measured(), clock=clock)
    refusals = iter([HttpResponse(status=503, headers=(("Retry-After", "7"),))])
    transport.on_send = lambda request, url: next(refusals, None) if "/query?" in url else None
    try:
        run = make(held).start(held.query, settings=DEADLINE)
        assert gate.wait_entered(WAIT)
        caller = Caller(svc.fetch, BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="full",
                                                   geoids=ri_geoids()[:2]))
        caller.start()
        _parked_for(clock, 1, "its time")
        assert clock.monotonic() == 0.0
        gate.release()
        assert _ended(run, clock).state == RunState.COMPLETED
        value, error = caller.outcome()
        assert error is None and value.complete and clock.monotonic() == 7.0
    finally:
        gate.release()
        svc.close(WAIT)


def _boundary_reads(clock, supervisor=None):
    from .test_boundary_service import measured
    from .tigerweb_support import service

    options = {} if supervisor is None else {"supervisor": supervisor}
    return service(measured(), clock=clock, **options)


@pytest.mark.parametrize("waits_for", ["another fetch's read", "a place to send"])
def test_a_boundary_fetchs_own_deadline_ends_it_before_a_later_wait(make, waits_for):
    from cendat.testing.tigerweb_kit import HttpResponse

    from .tigerweb_support import ri_by_state

    clock, supervisor, held = make.clock, Supervisor(1 if waits_for == "a place to send" else 4), None
    svc, transport, _ = _boundary_reads(clock, supervisor)
    reader = None
    busy = supervisor.timers(clock).join("busy")
    try:
        if waits_for == "a place to send":
            held = supervisor.admit_send("cendat-send-other", run_id=None, cancel=None)
            case = _retried(7.0)
            make(case).start(case.query)
        else:
            refusals = iter([HttpResponse(status=503, headers=(("Retry-After", "7"),))])
            transport.on_send = lambda request, url: next(refusals, None)
            reader = Caller(svc.fetch, ri_by_state())
            reader.start()
        _parked_for(clock, 1, "time")
        caller = Caller(svc.fetch, ri_by_state(), deadline=2.0)
        caller.start()
        _parked_for(clock, 1, waits_for)
        assert clock.monotonic() == 0.0
        stopped_at, leave = [], clock._leave

        def left(participant):
            if participant.name == "cendat-fetch-boundaries-" + ("1" if reader is None else "2"):
                stopped_at.append(clock.monotonic())
            leave(participant)

        clock._leave = left
        busy.leave()
        value, error = caller.outcome()
        assert error is None and not value.complete, clock.held_back()
        assert value.missing and all("deadline passed" in m.reason for m in value.missing)
        # Read as the fetch leaves the register, just after it woke its caller.
        assert until(lambda: stopped_at, WAIT) and stopped_at == [2.0], clock.held_back()
        if reader is not None:
            value, error = reader.outcome()
            assert error is None and value.complete and clock.monotonic() == 7.0
    finally:
        busy.leave()
        if held is not None:
            held.end()
        for token in svc.supervisor.begin_close():
            token.cancel()
        assert svc.supervisor.wait_until(lambda state, acts: not acts, WAIT)


def test_a_preview_and_a_key_check_leave_the_register(make):
    case = county_case(ONE)
    e = make(case)
    e.plan(case.query)
    assert e.check_credential().outcome in ("accepted", "unchecked")
    _nothing_left(e, make.clock)


def test_a_catalog_closed_in_a_wait_to_try_again_names_the_timer_still_ending(monkeypatch):
    clock, entered, go = VirtualClock(), threading.Event(), threading.Event()
    cat, fake, _ = catalog(clock=clock)
    cat.products()
    busy = cat.supervisor.timers(clock).join("busy")  # the wait does not end by itself
    real = clock_module.Timers._watch

    def held(self):
        entered.set()
        assert go.wait(WAIT)
        real(self)

    monkeypatch.setattr(clock_module.Timers, "_watch", held)
    fake.script(VARIABLES, status(503))
    caller = Caller(cat.variables, ACS5_2023)
    caller.start()
    try:
        _seen(entered, clock)
        assert "cendat-timer" in cat.close(0.0)
    finally:
        go.set()
        busy.leave()
    assert cat.close(WAIT) == () and caller.outcome()[1] is not None


# --------------------------------------------------------------------------
# The deadline, and what comes late
# --------------------------------------------------------------------------


@pytest.mark.parametrize("late", [False, True])
def test_a_reply_at_its_deadline_is_in_time_and_one_an_instant_later_is_not(make, late):
    case, clock = county_case(ONE), make.clock
    e = make(case)
    reads_whole(e.transport)  # no arrival is told before send returns
    real, first = e.transport.send, []

    def send(request, context):
        reply = real(request, context)
        if request.endpoint == "data" and not first:
            first.append(1)
            clock.advance(math.nextafter(1.0, 2.0) if late else 1.0)
        return reply

    e.transport.send = send
    run = _ended(e.start(case.query, settings=DEADLINE), clock)
    (work,) = [w for w in run.result().coverage.work if w.work.kind == "data"]
    assert [a.outcome for a in work.attempts] == (["retryable", "ok"] if late else ["ok"])
    assert work.attempts[0].kind == ("connection_error" if late else None)


def test_what_a_replaced_attempt_posts_changes_nothing(make, monkeypatch):
    case, clock, gate = county_case(ONE), make.clock, Gate("first", safety_net=False)
    case.on("data", Stall(gate, ignore_cancel=True))
    e = make(case)
    posts, settling, go = [], threading.Event(), threading.Event()
    real, settle = inflight.Mailbox.post, _Execution._settle_rows
    monkeypatch.setattr(inflight.Mailbox, "post", lambda self, generation: posts.append(
        (generation, real(self, generation))) or posts[-1][1])

    def held(self, *a, **kw):
        settling.set()
        assert go.wait(WAIT)
        return settle(self, *a, **kw)

    monkeypatch.setattr(_Execution, "_settle_rows", held)
    events = []
    try:
        run = e.start(case.query, settings=DEADLINE, on_event=events.append)
        assert gate.wait_entered(WAIT)
        clock.advance(30.0)
        _seen(settling, clock)  # the retry's reply was taken; the run is at work on it
        gate.release()  # the first attempt returns now
        assert e.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
        go.set()
        assert _ended(run, clock).state == RunState.COMPLETED
    finally:
        gate.release()
        go.set()
    generations = [g for g, _ in posts]
    assert len(set(generations)) == len(generations) and [g for g, taken in posts if not taken] == [generations[-1]]
    (work,) = [w for w in run.result().coverage.work if w.work.kind == "data"]
    assert [a.outcome for a in work.attempts] == ["retryable", "ok"] and run.result()[0].n_rows == 1
    assert run._core.dispatcher.join(WAIT)
    # The bytes are the retry's alone (the metadata's reply has none here).
    assert [x for x in events if isinstance(x, Progress)][-1].bytes == work.attempts[1].bytes
    _nothing_left(e, clock)


# --------------------------------------------------------------------------
# A run that stops with something out leaves nothing behind
# --------------------------------------------------------------------------


@pytest.mark.parametrize("by", ["cancel", "close", "internal error"])
def test_stopping_with_an_attempt_out_gives_it_up_and_leaves_nothing(make, monkeypatch, by):
    case, clock, gate = county_case(TWO), make.clock, Gate("held")
    case.on("data", Stall(gate, ignore_cancel=True))
    e = make(case)
    real, broken = inflight.Mailbox.next, []

    def next_(self):
        if by == "internal error" and gate.wait_entered(0) and not broken:
            broken.append(1)
            raise MemoryError("injected")
        return real(self)

    if by == "internal error":
        begin = inflight.Mailbox.launch

        def launch(self, item, *a, **kw):
            out = begin(self, item, *a, **kw)
            if item.ws is not None:
                assert gate.wait_entered(WAIT)
            return out

        monkeypatch.setattr(inflight.Mailbox, "launch", launch)
        monkeypatch.setattr(inflight.Mailbox, "next", next_)
    try:
        run = e.start(case.query)
        assert gate.wait_entered(WAIT)
        if by == "cancel":
            run.cancel()
        elif by == "close":
            left = e.close(0.0)
            assert any(n.startswith(f"cendat-send-{run.id}-w") for n in left)
        result = _ended(run, clock).result()
        work = [w for w in result.coverage.work if w.work.kind == "data"]
        assert [[a.outcome for a in w.attempts] for w in work] == [["fatal" if broken else "cancelled"], []]
        assert [w.state for w in work] == (["failed", "not_attempted"] if broken else ["cancelled", "cancelled"])
        assert result._account.outstanding() == {} and e._timers.entries() == ()
        (send,) = [a for a in e.supervisor.snapshot() if a.kind == "send"]
        assert send.lingering and until(lambda: not clock._register, WAIT), clock.held_back()
    finally:
        gate.release()
    if by != "close":
        _nothing_left(e, clock)
    assert e.close(WAIT) == ()


def test_a_key_check_is_ended_by_the_cancel_that_close_sets(make):
    case, clock, gate = county_case(ONE), make.clock, threading.Event()
    e = make(case)
    entered, real = threading.Event(), e.transport.send

    def held(request, context):
        entered.set()
        assert gate.wait(WAIT)
        return real(request, context)

    e.transport.send = held
    caller = Caller(e.check_credential)
    try:
        caller.start()
        _seen(entered, clock)
        assert set(e.close(0.0)) - {"cendat-timer"} <= {"cendat-send-key-check-1"}
        value, error = caller.outcome()
        assert error is None and value.outcome == "unchecked" and "cancelled" in value.reason
        assert until(lambda: not clock._register, WAIT), clock.held_back()
        assert e._timers.entries() == () and e.in_flight() == 1  # the send lingers until it returns
    finally:
        gate.set()
    assert e.close(WAIT) == () and e.redactor.count == 0


def _close_held_before_it_cancels(monkeypatch, e, dropped, go):
    """``close()`` on a thread of its own, held once it has begun and the
    waits are dropped, before any cancel is set."""
    real = e.supervisor.begin_close_with_helper

    def begin(helper):
        out = real(helper)
        dropped.set()
        assert go.wait(WAIT)
        return out

    monkeypatch.setattr(e.supervisor, "begin_close_with_helper", begin)
    closer = Caller(e.close, WAIT)
    closer.start()
    return closer


@pytest.mark.parametrize("net", [0.25, 3600.0])
def test_a_run_in_a_backoff_ends_cancelled_though_close_dropped_its_wait_first(make, monkeypatch, net):
    monkeypatch.setattr(inflight, "_RECHECK", net)
    clock, case = make.clock, _retried(5.0)
    e = make(case)
    busy = e._timers.join("busy")
    parks, boxes, real = threading.Semaphore(0), [], inflight.Mailbox._waiting_for

    def waiting_for(self):
        boxes.append(self)
        parks.release()
        return real(self)

    monkeypatch.setattr(inflight.Mailbox, "_waiting_for", waiting_for)
    dropped, go = threading.Event(), threading.Event()
    try:
        run = e.start(case.query)
        _parked_for(clock, 1, "the time")
        closer = _close_held_before_it_cancels(monkeypatch, e, dropped, go)
        _seen(dropped, clock)
        assert e._timers.entries() == () and not run._core.cancel.cancelled
        while parks.acquire(blocking=False):
            pass
        if net > WAIT:
            boxes[-1].wake.set()  # a look at the worst moment
        for _ in range(1 if net > WAIT else 2):
            assert parks.acquire(timeout=WAIT), clock.held_back()  # it looked, and parked again
        assert not run.wait(0)
    finally:
        go.set()
        busy.leave()
    assert closer.outcome() == ((), None)
    result = _ended(run, clock).result()
    assert run.state == RunState.CANCELLED and [f.kind for f in result.failures] == ["cancelled"]
    (work,) = [w for w in result.coverage.work if w.work.kind == "data"]
    assert [(a.outcome, a.wait_before_next) for a in work.attempts] == [("retryable", 5.0)]
    assert result._account.outstanding() == {}


@pytest.mark.parametrize("reply", ["an answer", "a failure to retry"])
def test_an_outcome_recorded_before_close_cancels_is_still_taken(make, monkeypatch, reply):
    clock, case = make.clock, county_case(TWO)
    if reply != "an answer":
        case.on("data", Retryable(retry_after=5.0))
    e = make(case)
    paused, look, dropped, go = (threading.Event() for _ in range(4))
    _nth_outcome_waits(monkeypatch, 2, paused, look)  # the first is the metadata's
    try:
        run = e.start(case.query)
        _seen(paused, clock)
        closer = _close_held_before_it_cancels(monkeypatch, e, dropped, go)
        _seen(dropped, clock)
        look.set()
        if reply == "an answer":
            _ended(run, clock)  # its next send is refused a place: the engine is closing
        else:
            _parked_for(clock, 1, "the time")
    finally:
        look.set()
        go.set()
    assert closer.outcome() == ((), None)
    result = _ended(run, clock).result()
    first, second = [w for w in result.coverage.work if w.work.kind == "data"]
    assert run.state == RunState.CANCELLED and second.state == "cancelled" and second.attempts == ()
    assert (first.state, [a.outcome for a in first.attempts]) == (
        ("answered", ["ok"]) if reply == "an answer" else ("cancelled", ["retryable"]))
    assert result._account.outstanding() == {} and "exception" not in [f.kind for f in result.failures]


@pytest.mark.parametrize("error", [MemoryError, _Cancelled])
@pytest.mark.parametrize("point", ["settled, its steps not resumed", "checked, settle not returned"])
@pytest.mark.parametrize("leaf", ["a plain leaf", "a chunk of a join"])
def test_what_a_reply_was_checked_into_is_given_back_if_its_steps_never_get_it(make, monkeypatch, leaf, point, error):
    from cendat.engine import attempts as A
    from cendat.engine import execute as X

    case = county_case(TWO) if leaf == "a plain leaf" else wide_case(60, ONE)
    e, intakes, closed = make(case), [], []
    real_close = X._Intake.close

    def fail(result):
        """Raise for the first data reply that made an intake."""
        if result is not None and result[0] == "ok" and not intakes:
            intake = result[1][1]
            intakes.append(intake)
            assert any(intake.account.outstanding().values())  # its body, or the rows of one that was read as it arrived
            assert (intake.staged_bytes() > 0) == (leaf == "a plain leaf")
            raise error()

    def close(self):
        closed.append(self)
        real_close(self)

    monkeypatch.setattr(X._Intake, "close", close)
    if point.startswith("settled"):
        hear = _Execution._hear

        def heard(self):
            hand = hear(self)
            if hand is not None:
                fail(hand.sending.result)
            return hand

        monkeypatch.setattr(_Execution, "_hear", heard)
    else:
        settle = A.settle

        def settled(ctx, sending, *told):
            outcome = settle(ctx, sending, *told)
            if sending.ws is not None:
                fail((outcome.status, outcome.value, outcome.started))
            return outcome

        monkeypatch.setattr(A, "settle", settled)
    run = _ended(e.start(case.query), make.clock)
    result = run.result()
    assert intakes and intakes[0] in closed and intakes[0].staged_bytes() == 0
    assert result._account.outstanding() == {} and result[0].n_rows == 0
    assert result._account.used("rows") == 0
    first = [w for w in result.coverage.work if w.work.kind == "data"][0]
    if error is MemoryError:
        assert run.state == RunState.INCOMPLETE and first.state == "failed" and first.failure.kind == "exception"
        assert [(a.outcome, a.kind) for a in first.attempts] == [("fatal", "exception")]
    else:
        assert run.state == RunState.CANCELLED and first.state == "cancelled" and first.attempts == ()
    _nothing_left(e, make.clock)


@pytest.mark.parametrize("answer", ["a table", "no content"])
def test_a_cancel_just_after_a_reply_was_recorded_is_pinned_as_it_is(make, monkeypatch, answer):
    """The reply came first, so it stands. An HTTP 204 settles its leaf as
    empty, and its attempt is recorded. A table meets the cancel at the first
    batch of its check: its bytes are counted, its work ends cancelled, and
    its attempt is recorded as cancelled with the status and the bytes the
    service gave: a request was made and answered, and not used."""
    case, runs, ready, events = county_case(TWO), [], threading.Event(), []
    if answer == "no content":
        case.on("data", Empty(), where={"state": "10"})
    e, real = make(case), inflight._Attempt.complete
    reads_whole(e.transport)  # one read as it arrived is checked by the time it is recorded, and stands

    def complete(self, outcome):
        told = real(self, outcome)
        if threading.current_thread().name.endswith("-w000001-1"):
            assert ready.wait(WAIT)
            runs[0].cancel()
        return told

    monkeypatch.setattr(inflight._Attempt, "complete", complete)
    runs.append(e.start(case.query, on_event=events.append))
    ready.set()
    run = _ended(runs[0], make.clock)
    result = run.result()
    assert run._core.dispatcher.join(WAIT)
    ends = [(type(x).__name__, x.work_id, getattr(x, "state", None) or x.outcome) for x in events
            if isinstance(x, (AttemptFinished, WorkFinished))]
    size = [x for x in events if isinstance(x, Progress)][-1].bytes
    records = [(w.work.id, w.state, [(a.outcome, a.status, a.bytes) for a in w.attempts]) for w in result.coverage.work]
    assert run.state == RunState.CANCELLED and result[0].n_rows == 0
    if answer == "a table":
        assert records == [("w000001", "cancelled", [("cancelled", 200, 135)]), ("w000002", "cancelled", [])] and size == 135
        assert ends == [("AttemptFinished", "w000001", "cancelled"), ("WorkFinished", "w000001", "cancelled"),
                        ("WorkFinished", "w000002", "cancelled")]
    else:
        assert records == [("w000001", "empty", [("empty", 204, 0)]), ("w000002", "cancelled", [])] and size == 0
        assert ends == [("AttemptFinished", "w000001", "empty"), ("WorkFinished", "w000001", "empty"),
                        ("WorkFinished", "w000002", "cancelled")]


@pytest.mark.parametrize("what", ["a backoff", "a send's deadline"])
def test_a_run_on_the_real_clock_is_woken_at_its_time(make, what):
    """With every periodic look an hour away, only the engine's timer can
    end these waits."""
    case, gate = county_case(ONE), Gate("held", safety_net=False)
    settings = RunSettings()
    if what == "a backoff":
        case.on("data", Retryable(retry_after=0.05))
    else:
        case.on("data", Stall(gate, ignore_cancel=True), Retryable(retry_after=0.02))
        settings = RunSettings(timeout=0.2, deadline=0.2, retries=9)
    e = make(case, clock=Clock())
    try:
        run = e.start(case.query, settings=settings)
        assert run.wait(WAIT * 2), e.supervisor.snapshot()
        (work,) = [w for w in run.result().coverage.work if w.work.kind == "data"]
        assert run.state == RunState.COMPLETED and work.attempts[0].outcome == "retryable"
        assert (work.attempts[0].kind == "connection_error") == (what != "a backoff")
    finally:
        gate.release()


def test_an_outcome_posted_and_not_taken_is_discarded_with_its_bytes_counted(make, monkeypatch):
    case, clock = county_case(TWO), make.clock
    e = make(case)
    real, broken, size = inflight.Mailbox.next, [], []

    def next_(self):
        outs = list(self._out.values())
        if outs and outs[0].item.ws is not None and not broken:
            assert self.wake.wait(WAIT) and self._posted, "nothing was posted"
            broken.append(1)
            size.append(outs[0].attempt.outcome[1].bytes)
            raise MemoryError("injected")
        return real(self)

    monkeypatch.setattr(inflight.Mailbox, "next", next_)
    events = []
    run = _ended(e.start(case.query, on_event=events.append), clock)
    result = run.result()
    work = [w for w in result.coverage.work if w.work.kind == "data"]
    assert [w.state for w in work] == ["failed", "not_attempted"] and [a.kind for a in work[0].attempts] == ["exception"]
    assert result._account.outstanding() == {} and result[0].n_rows == 0
    assert run._core.dispatcher.join(WAIT)
    assert size[0] > 0 and [x for x in events if isinstance(x, Progress)][-1].bytes == size[0]
    _nothing_left(e, clock)


def _join_returning_sends(supervisor):
    """A send can leave the register before it gives back its clock
    count or drops the last reference on its thread."""
    for thread in supervisor.ended_threads():
        if thread.name.startswith("cendat-send-"):
            thread.join(WAIT)
            assert not thread.is_alive(), thread.name


def test_a_cancelled_unwinding_records_each_attempt_given_up_once(make):
    """What a coordinator with several attempts out does at a cancel, asked
    of its parts: one was answered and not taken, one is on the wire. The
    answer is recorded with what the service gave."""
    from cendat.engine import attempts as A

    s, clock, token = Supervisor(4), VirtualClock(), CancelToken()
    recorded, go = [], threading.Event()

    class Context:
        received_bytes = 0
        _mailbox = inflight.Mailbox(s.timers(clock), token)

        def attempt(self, ws, outcome, *, started, status=None, nbytes=None, ended=None):
            recorded.append((ws, outcome, status, nbytes, started, ended))

    ctx, box = Context(), Context._mailbox
    reply = Reply(outcome="document", status=200, bytes=7, document={})
    answered, held = A.Sending("answered", "data", 0, (), None), A.Sending("held", "data", 0, (), None)
    waiting = A.Sending("waiting", "data", 0, (), None)
    try:
        box.launch(answered, s.admit_send("cendat-send-a", run_id=None, cancel=token), lambda: reply, 10.0)
        assert box.wake.wait(WAIT)
        box.launch(held, s.admit_send("cendat-send-b", run_id=None, cancel=token), lambda: go.wait(WAIT), 10.0)
        box.later(waiting, 3.0)
        token.cancel()
        A.unwind(ctx, cancelled=True)
        A.unwind(ctx, cancelled=True)  # nothing is left to account for
        assert recorded == [("answered", "cancelled", 200, 7, 0.0, 0.0), ("held", "cancelled", None, None, 0.0, None)]
        assert ctx.received_bytes == 7 and s.timers(clock).entries() == ()
    finally:
        go.set()
        box.close()
    assert s.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
    _join_returning_sends(s)
    assert clock._register == [] and token._callbacks == []


# --------------------------------------------------------------------------
# Rules a later change must not lose
# --------------------------------------------------------------------------


@pytest.mark.parametrize("make_clock", [Clock, VirtualClock])
def test_an_owner_that_nothing_could_wake_refuses_to_park_and_says_what_it_waits_for(make_clock):
    with inflight.Mailbox(Supervisor(1).timers(make_clock()), CancelToken(), "run r-1") as box:
        with pytest.raises(RuntimeError) as info:
            box.next()
    assert "run r-1 would wait for an outcome or a time to try again" in str(info.value)
    assert "no attempt out and nothing armed" in str(info.value)


def test_nothing_of_the_coordinator_keeps_a_reply_alive_while_its_work_settles(make, monkeypatch):
    class Weak(Reply):
        __slots__ = ("__weakref__",)

    case, refs, alive = county_case(TWO), [], []
    e = make(case)
    real_send, real_do = e.transport.send, _Execution._do

    def send(request, context):
        reply = real_send(request, context)
        if request.endpoint != "data":
            return reply
        reply = Weak(**{f.name: getattr(reply, f.name) for f in dataclasses.fields(Reply)})
        refs.append(weakref.ref(reply))
        return reply

    def steps(self, ws):
        """The real steps up to the reply; then settle holding nothing."""
        real = real_do(self, ws)
        sent = yield next(real)
        _, (_, intake, _), _ = sent.take()
        real.close()
        intake.close()
        del intake, real
        assert e.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
        _join_returning_sends(e.supervisor)
        assert until(lambda: not any(t.name.startswith("cendat-send-") for t in threading.enumerate()), WAIT)
        alive.append(refs[-1]() is not None)
        self._end(ws, "empty", rows=0)

    monkeypatch.setattr(e.transport, "send", send)
    monkeypatch.setattr(_Execution, "_do", steps)
    _ended(e.start(case.query), make.clock)
    assert alive == [False, False]


def test_no_module_of_the_engine_sleeps():
    """A wait of the engine is an entry of its timer queue. Only the clock
    has a sleep, for tests and tools."""
    found = []
    for path in sorted(Path(cendat.engine.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) == "sleep":
                found.append(path.name)
    assert found == ["clock.py"]


def test_an_attempt_is_recorded_on_the_runs_thread(make, monkeypatch):
    real, threads = _Context.attempt, []
    monkeypatch.setattr(_Context, "attempt", lambda self, *a, **kw: threads.append(threading.current_thread().name) or real(
        self, *a, **kw))
    case, events = _retried(1.0), []
    e = make(case)
    run = _ended(e.start(case.query, on_event=events.append), make.clock)
    assert run._core.dispatcher.join(WAIT)
    assert set(threads) == {f"cendat-run-{run.id}"} and len([x for x in events if isinstance(x, AttemptFinished)]) == 2
    ats = [x.at for x in events]
    assert ats == sorted(ats)


def test_a_timer_that_cannot_register_leaves_the_queue_usable(monkeypatch):
    s = Supervisor(1)
    timers, real = s.timers(Clock()), clock_module.Handoff
    monkeypatch.setattr(clock_module, "Handoff", lambda: (_ for _ in ()).throw(MemoryError()))
    timers.arm(3600.0 + Clock().monotonic(), threading.Event())
    assert not timers.running and s.snapshot() == ()
    monkeypatch.setattr(clock_module, "Handoff", real)
    wake = threading.Event()
    timers.arm(0.0, wake)
    assert wake.wait(WAIT)
    timers.close()
    assert s.wait_until(lambda state, acts: not acts, WAIT)
