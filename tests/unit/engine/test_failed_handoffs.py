"""What is handed from one owner to the next when something fails on the way.

A finished send is posted to its owner, a finding is taken from the mailbox
and settled, a place is granted and used, a thread is started, a time is armed.
At each of these moments something else may raise. Whatever does, nothing stays
reserved, registered, counted or armed, and the owner learns how its attempt
ended. Each failure is injected where it is described, once."""

import threading
from collections import deque

import pytest

from cendat.contracts import Budgets, EngineSettings, Progress, Reply, RunSettings, RunState
from cendat.engine import CancelToken, Credential, create_engine
from cendat.engine import attempts as A
from cendat.engine import inflight as I
from cendat.engine import scheduler as S
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.supervisor import Supervisor, ThreadLife
from cendat.testing import (
    TEST_KEY,
    HttpResponse,
    ReferenceEngine,
    Scenario,
    ThrottlingScenarioTransport,
    county_case,
    tract_case,
    wide_case,
)
from cendat.testing.http import http_transport

from .catalog_support import until

WAIT = 15
ONE = {"10": ["001"]}
BODY = b'[["NAME", "state"], ["Rhode Island", "44"]]'


class Interrupt(BaseException):
    """Stands for an interruption (``KeyboardInterrupt`` and the like)."""


@pytest.fixture
def make():
    made = []

    def build(*cases, **settings):
        clock = VirtualClock()
        made.append(ReferenceEngine(Scenario(*cases), Credential(TEST_KEY), clock=clock,
                                    transport=ThrottlingScenarioTransport(clock=clock), settings=EngineSettings(**settings)))
        return made[-1]

    yield build
    for e in made:
        e.close(WAIT)


@pytest.fixture
def checks():
    """Engines over the HTTP transport, whose service accepts every key."""
    made = []

    def build(clock=None, **settings):
        clock = clock if clock is not None else VirtualClock()
        transport, _ = http_transport(lambda request: HttpResponse(200, (), BODY), clock=clock)
        made.append((create_engine(Credential(TEST_KEY), clock=clock, transport=transport,
                                   settings=EngineSettings(**settings)), transport))
        return made[-1][0]

    yield build
    for e, transport in made:
        e.close(WAIT)
        transport.close()


@pytest.fixture
def quiet_threads(monkeypatch):
    """A thread that raises says so here and not to the test's runner."""
    raised = []
    monkeypatch.setattr(threading, "excepthook", raised.append)
    return raised


def nothing_left(e):
    """No send is registered, no byte is counted and no thread is waited for."""
    grants = e.supervisor.grants
    assert until(lambda: e.supervisor.count("send") == 0, WAIT), e.supervisor.names()
    assert grants.bytes.total == 0 and not grants._out and grants.waiting() == ()
    assert [h.out for h in grants._hosts.values() if h.out] == []
    if isinstance(e.clock, VirtualClock):
        assert until(lambda: " 1 out" not in e.clock.held_back(), WAIT), e.clock.held_back()
    assert e.close(WAIT) == () and e.supervisor.state == "closed" and e.supervisor.lives() == ()


def contexts(monkeypatch):
    """The context of every run that begins an attempt, by what it asks for."""
    seen, begin = {}, A.begin

    def noted(ctx, sending):
        seen[sending.kind] = ctx
        return begin(ctx, sending)

    monkeypatch.setattr(A, "begin", noted)
    return seen


# --------------------------------------------------------------------------
# The post
# --------------------------------------------------------------------------


class Full(deque):
    """A queue whose first append finds no memory."""

    def __init__(self, *args):
        super().__init__(*args)
        self.met = False

    def append(self, item):
        if not self.met:
            self.met = True
            raise MemoryError("no memory to post")
        super().append(item)


@pytest.mark.parametrize("case", [lambda: county_case(ONE), tract_case], ids=["one request", "a listing first"])
def test_a_send_whose_post_finds_no_memory_still_ends_and_its_owner_is_told(make, monkeypatch, quiet_threads, case):
    monkeypatch.setattr(I, "_RECHECK", 3600.0)  # its owner is woken: it does not look by itself
    case, begin, queues = case(), A.begin, []

    def begun(ctx, sending):
        if sending.kind == "data" and not queues:
            ctx.mailbox._posted = Full(ctx.mailbox._posted)
            queues.append(ctx.mailbox._posted)
        return begin(ctx, sending)

    monkeypatch.setattr(A, "begin", begun)
    e = make(case, max_in_flight=1)
    run = e.start(case.query)
    assert run.wait(WAIT), e.clock.held_back()
    assert queues[0].met and run.state == RunState.COMPLETED
    nothing_left(e)


def test_a_send_whose_post_raises_before_it_is_accepted_still_ends_and_its_owner_is_told(make, monkeypatch, quiet_threads):
    monkeypatch.setattr(I, "_RECHECK", 3600.0)
    case, post, met = county_case(ONE), I.Mailbox.post, []

    def stopped(self, generation):
        out = self._out.get(generation)
        if out is not None and out.item.kind == "data" and not met:
            met.append(1)
            raise Interrupt()
        return post(self, generation)

    monkeypatch.setattr(I.Mailbox, "post", stopped)
    e = make(case, max_in_flight=1)
    run = e.start(case.query)
    assert run.wait(WAIT), e.clock.held_back()
    assert met and run.state.terminal
    nothing_left(e)


def test_whatever_the_end_of_a_send_raises_the_rest_of_its_end_is_done(make, monkeypatch, quiet_threads):
    """The hold on the key, the place and the count on the clock are given
    back one after another, each whatever the one before did."""
    case = county_case(ONE)
    e = make(case, max_in_flight=1)
    hooks, met = e._send_hooks, []

    def broken(activity, credential):
        release, late = hooks(activity, credential)

        def releasing():
            release()
            met.append(1)
            raise MemoryError("as the key is let go")

        return releasing, late

    monkeypatch.setattr(e, "_send_hooks", broken)
    run = e.start(case.query)
    assert run.wait(WAIT) and met and run.state == RunState.COMPLETED
    nothing_left(e)


# --------------------------------------------------------------------------
# A finding that was taken and is not settled
# --------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["as it is taken", "as it is settled"])
@pytest.mark.parametrize("kind", ["data", "lookup", "metadata"])
def test_a_finding_whose_settling_never_begins_gives_back_all_it_held(make, monkeypatch, where, kind):
    case = tract_case()
    seen, handles, met = contexts(monkeypatch), [], []
    init, settle, catch_up = A.Handle.__init__, A.settle, S.Requester.catch_up
    asked = []
    begin = A.begin

    def begun(ctx, sending):
        asked.append(sending.kind)
        return begin(ctx, sending)

    def once():
        if not met and asked[-1] == kind:
            met.append(1)
            raise OSError("no more")

    def made(self, *args, **kw):
        init(self, *args, **kw)
        handles.append(self)

    def caught_up(self):
        if where == "as it is taken":
            once()
        return catch_up(self)

    def settled(ctx, sending, *told):
        if where == "as it is settled":
            once()
        return settle(ctx, sending, *told)

    monkeypatch.setattr(A, "begin", begun)
    monkeypatch.setattr(A.Handle, "__init__", made)
    monkeypatch.setattr(A, "settle", settled)
    monkeypatch.setattr(S.Requester, "catch_up", caught_up)
    e = make(case, max_in_flight=1)
    run = e.start(case.query)
    assert run.wait(WAIT) and met
    ctx = seen[kind]
    assert ctx.account.outstanding() == {} and ctx.mailbox.requester.live == 0
    assert all(h.state in ("taken", "discarded") for h in handles), handles
    if kind == "data":
        # What the service sent was received, and is recorded with the failure.
        assert run.state == RunState.INCOMPLETE
        (attempt,) = [a for w in run.result().coverage.work for a in w.attempts if a.outcome == "fatal"]
        assert (attempt.kind, attempt.status) == ("exception", 200) and attempt.bytes > 0
        assert ctx.received_bytes >= attempt.bytes
    nothing_left(e)


def test_a_chunk_that_is_never_settled_gives_back_the_promise_of_its_join(make, monkeypatch):
    """The engine has room for one join at a time: a promise nobody gives
    back would stop every run after it."""
    mib = 1024 * 1024
    case, settle, met = wide_case(60), A.settle, []

    def settled(ctx, sending, *told):
        if sending.kind == "data" and not met:
            met.append(1)
            raise OSError("before it is settled")
        return settle(ctx, sending, *told)

    monkeypatch.setattr(A, "settle", settled)
    e = make(case, bytes_in_flight=2 * mib)
    settings = RunSettings(budgets=Budgets(reply_bytes=mib, bytes_in_flight=mib))
    first = e.start(case.query, settings=settings)
    assert first.wait(WAIT) and first.state == RunState.INCOMPLETE and met
    assert e.supervisor.grants.bytes.total == 0
    second = e.start(case.query, settings=settings)
    assert second.wait(WAIT), e.supervisor.grants.waiting()
    assert second.state == RunState.COMPLETED
    nothing_left(e)


# --------------------------------------------------------------------------
# A grant, a thread and a time that outlive whoever asked for them
# --------------------------------------------------------------------------


@pytest.mark.parametrize("error", [OSError, Interrupt])
@pytest.mark.parametrize("nth", [1, 2], ids=["the first request", "the second"])
def test_a_grant_that_is_never_taken_is_given_back(make, monkeypatch, error, nth):
    case, take, calls = county_case(ONE), S.Grants.take, []

    def stopped(self, waiter):
        calls.append(waiter)
        if len(calls) == nth:
            raise error("before the grant is taken")
        return take(self, waiter)

    monkeypatch.setattr(S.Grants, "take", stopped)
    e = make(case, max_in_flight=1)
    run = e.start(case.query)
    assert run.wait(WAIT) and run.state.terminal and len(calls) >= nth
    nothing_left(e)


def test_a_grant_that_was_waited_for_and_never_taken_is_given_back(monkeypatch):
    clock, s = VirtualClock(), Supervisor(1, 100)
    timers, take = s.timers(clock), S.Grants.take
    box = I.Mailbox(timers, CancelToken())
    box.requester = s.grants.requester("an owner", clock=clock)
    busy = s.admit_send("busy", run_id=None, cancel=None)
    assert box.ask("item", S.Want("it", cancel=None, ceiling=10), lambda grant: None) is None

    def stopped(self, waiter):
        raise OSError("before the grant is taken")

    monkeypatch.setattr(S.Grants, "take", stopped)
    busy.end()
    kind, item, verdict, error = box.next()
    monkeypatch.setattr(S.Grants, "take", take)
    assert (kind, item, verdict, type(error)) == ("settled", "item", "raised", OSError)
    assert s.count("send") == 0 and s.grants.bytes.total == 0 and box.requester.live == 0
    box.close()
    timers.close()


class Unreadable(VirtualClock):
    """A clock that cannot be read once, when told so."""

    broken = False

    def monotonic(self):
        if self.broken:
            self.broken = False
            raise RuntimeError("the clock could not be read")
        return super().monotonic()


@pytest.mark.parametrize("name", ["take", "wait"], ids=["as it is taken", "once it was waited for"])
def test_a_key_check_that_fails_between_its_grant_and_its_send_gives_the_grant_back(checks, monkeypatch, name):
    clock = Unreadable()
    e = checks(clock, max_in_flight=1)
    call = getattr(S.Grants, name)

    def given(self, *args, **kw):
        grant = call(self, *args, **kw)
        clock.broken = True
        return grant

    monkeypatch.setattr(S.Grants, name, given)
    with pytest.raises(RuntimeError, match="could not be read"):
        e.check_credential(timeout=5)
    monkeypatch.undo()
    clock.broken = False
    assert e._key_checks.live == 0 and e.supervisor.count("send") == 0
    assert e.check_credential(timeout=5).accepted
    nothing_left(e)


class Refusing(set):
    """A set that takes nothing the first time."""

    met = False

    def add(self, item):
        if not self.met:
            self.met = True
            raise Interrupt()
        super().add(item)


@pytest.mark.parametrize("where", ["as it is made", "as it is registered", "once it is registered"])
def test_an_interruption_while_a_place_is_given_leaves_nothing_of_it(checks, monkeypatch, where):
    e = checks(max_in_flight=1)
    s, met = e.supervisor, []
    init, add = S.Grant.__init__, s._add

    def made(self, *args):
        if not met:
            met.append(1)
            raise Interrupt()
        init(self, *args)

    def added(kind, *args):
        if kind == "send" and not met:
            met.append(1)
            raise Interrupt()
        return add(kind, *args)

    if where == "as it is made":
        monkeypatch.setattr(S.Grant, "__init__", made)
    elif where == "as it is registered":
        monkeypatch.setattr(s, "_add", added)
    else:
        s.grants._out = Refusing()
    with pytest.raises(Interrupt):
        e.check_credential(timeout=5)
    assert met or s.grants._out.met
    assert s.grants.bytes.total == 0 and e._key_checks.live == e._key_checks.waiting == 0 and s.count("send") == 0
    assert e.check_credential(timeout=5).accepted
    nothing_left(e)


@pytest.mark.parametrize("prefix,times", [("cendat-timer", 1), ("cendat-timer", 99), ("cendat-send", 1)])
def test_a_thread_that_never_came_up_is_not_waited_for(make, monkeypatch, prefix, times):
    start, stopped = threading.Thread.start, []

    def interrupted(self):
        if self.name.startswith(prefix) and len(stopped) < times:
            stopped.append(self.name)
            raise Interrupt()
        start(self)

    monkeypatch.setattr(threading.Thread, "start", interrupted)
    case = county_case(ONE)
    e = make(case)
    run = e.start(case.query)
    assert run.wait(WAIT) and stopped
    monkeypatch.undo()
    assert run.state == (RunState.COMPLETED if prefix == "cendat-timer" else RunState.FAILED)
    nothing_left(e)


def test_a_thread_that_came_up_after_its_start_was_taken_back_is_waited_for():
    """Taking a start back drops its life only when no thread shows: one that
    is up is the engine's until it returns."""
    s, go, up = Supervisor(1), threading.Event(), threading.Event()
    life = s.life()

    def held():
        up.set()
        go.wait(WAIT)

    life.start(threading.Thread(target=life.wrap(held), name="cendat-test-up", daemon=True))
    assert up.wait(WAIT)
    life.withdrawn()
    assert s.lives() == (life,)
    go.set()
    life.join(WAIT)
    assert s.lives() == ()
    never = s.life()
    thread = threading.Thread(target=never.wrap(held), name="cendat-test-never", daemon=True)
    never.thread = thread
    s._track(never)
    never.withdrawn()
    assert s.lives() == ()


@pytest.mark.parametrize("clock", [Clock, VirtualClock])
def test_a_deadline_interrupted_as_it_is_armed_goes_with_its_waiter(monkeypatch, clock):
    clock, s = clock(), Supervisor(1)
    timers, grants = s.timers(clock), s.grants
    owner, arm = grants.requester("owner"), timers.arm
    back = timers.join("holds time back")
    busy = grants.wait(owner, S.Want("first", cancel=None, ceiling=1), timers)

    def armed(*args, **kw):
        arm(*args, **kw)
        raise Interrupt()

    monkeypatch.setattr(timers, "arm", armed)
    with pytest.raises(Interrupt):
        grants.wait(owner, S.Want("second", cancel=None, ceiling=1), timers, ends_at=clock.monotonic() + 3600.0)
    assert timers.entries() == () and grants.waiting() == ()
    busy.abandon()
    back.leave()
    timers.close()


def test_a_grant_is_not_kept_by_the_send_that_ended():
    """Neither keeps the other, so neither waits for the collector."""
    s = Supervisor(1)
    waiter = s.grants.ask(s.grants.requester("r"), S.Want("it", cancel=None, ceiling=1), threading.Event())
    activity = s.grants.take(waiter).activity
    activity.end()
    assert activity.grant is None


# --------------------------------------------------------------------------
# What a reply was, when nobody takes it
# --------------------------------------------------------------------------


def test_a_reply_dropped_as_its_owner_stops_is_still_known_by_its_facts(monkeypatch):
    """The owner takes its attempt off the file; the send's thread, refused,
    drops the reply; then the owner asks what it was."""
    clock, s = VirtualClock(), Supervisor(1)
    timers = s.timers(clock)
    box = I.Mailbox(timers, CancelToken())
    activity = s.admit_send("cendat-send-test", run_id=None, cancel=None)
    at_post, off, dropped = threading.Event(), threading.Event(), threading.Event()
    post, unfile, drop = box.post, box._unfile, I._Attempt.drop

    def posting(generation):
        at_post.set()
        assert off.wait(WAIT)
        return post(generation)

    def unfiled(out):
        unfile(out)
        off.set()
        assert dropped.wait(WAIT)

    def noted(self):
        drop(self)
        dropped.set()

    monkeypatch.setattr(box, "post", posting)
    monkeypatch.setattr(box, "_unfile", unfiled)
    monkeypatch.setattr(I._Attempt, "drop", noted)
    box.launch("item", activity, lambda: Reply(outcome="empty", status=204), 12.0)
    assert at_post.wait(WAIT)
    ((item, verdict, value, moment),) = box.stop()
    assert (item, verdict, value.outcome, value.status, moment) == ("item", "reply", "empty", 204, 0.0)
    box.close()
    timers.close()


@pytest.mark.parametrize("error", [Interrupt, MemoryError])
def test_a_start_interrupted_once_its_send_had_posted_records_what_the_service_sent(make, monkeypatch, error):
    case, start, met = county_case(ONE), ThreadLife.start, []

    def interrupted(self, thread):
        start(self, thread)
        if thread.name.startswith("cendat-send") and "-w000001-" in thread.name and not met:
            met.append(thread)
            thread.join(WAIT)
            raise error()

    monkeypatch.setattr(ThreadLife, "start", interrupted)
    seen, events = contexts(monkeypatch), []
    e = make(case)
    run = e.start(case.query, on_event=events.append)
    assert run.wait(WAIT) and met and run.state == RunState.INCOMPLETE
    nothing_left(e)
    (work,) = [w for w in run.result().coverage.work if w.work.id == "w000001"]
    (attempt,) = work.attempts
    assert (attempt.outcome, attempt.kind, attempt.status) == ("fatal", "exception", 200) and attempt.bytes > 0
    ctx = seen["data"]
    assert ctx.received_bytes == attempt.bytes and ctx.account.outstanding() == {}
    assert [x.bytes for x in events if isinstance(x, Progress)][-1] == attempt.bytes


def test_an_owner_that_breaks_off_as_a_reply_is_dropped_still_counts_its_bytes(make, monkeypatch):
    case = county_case(ONE)
    at_post, off, dropped = threading.Event(), threading.Event(), threading.Event()
    post, unfile, drop, decided = I.Mailbox.post, I.Mailbox._unfile, I._Attempt.drop, I.Mailbox._decided
    seen = contexts(monkeypatch)

    def data(out):
        return out is not None and out.item.kind == "data"

    def posting(self, generation):
        if data(self._out.get(generation)):
            at_post.set()
            assert off.wait(WAIT)
        return post(self, generation)

    def deciding(self, out, now):
        if data(out):
            assert at_post.wait(WAIT)
            raise OSError("the owner breaks off")
        return decided(self, out, now)

    def unfiled(self, out):
        unfile(self, out)
        if data(out):
            off.set()
            assert dropped.wait(WAIT)

    def noted(self):
        drop(self)
        dropped.set()

    monkeypatch.setattr(I.Mailbox, "post", posting)
    monkeypatch.setattr(I.Mailbox, "_decided", deciding)
    monkeypatch.setattr(I.Mailbox, "_unfile", unfiled)
    monkeypatch.setattr(I._Attempt, "drop", noted)
    monkeypatch.setattr(I, "_RECHECK", 0.01)  # its owner looks while the send is still at its post
    e = make(case)
    run = e.start(case.query)
    assert run.wait(WAIT) and dropped.is_set() and run.state == RunState.INCOMPLETE
    assert seen["data"].received_bytes > 0
    nothing_left(e)
