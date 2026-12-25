"""A reply is checked, and its rows staged, on its send's thread; the run's
thread takes one finished value and writes the run. (Here a reply that is read
whole and checked after its arrival; one that is read as it arrives has its tests
in ``test_streams.py``.)

What is held while that happens has one owner at every moment, whatever stops
it: each way out is walked here with the thread that was held let go last.
Interleavings are set up with events, every wait has its own limit, and every
periodic look is an hour away."""

import gc
import threading
import weakref

import pytest

from cendat.contracts import AttemptFinished, Budgets, Progress, Reply, ReplyTable, Request, RunSettings, RunState
from cendat.contracts.ids import ProductRef
from cendat.engine import CancelToken, Credential
from cendat.engine import attempts as A
from cendat.engine import checks as C
from cendat.engine import clock as clock_module
from cendat.engine import execute as X
from cendat.engine import inflight
from cendat.engine import store as S
from cendat.engine.clock import VirtualClock
from cendat.engine.resolve import _Context
from cendat.engine.work import _Internal
from cendat.testing import TEST_KEY, Empty, Fatal, ReferenceEngine, Scenario, county_case, tract_case, wide_case

from .arrivals import reads_whole
from .catalog_support import Caller, until
from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name

pytestmark = pytest.mark.usefixtures("delayed_threads")

WAIT = 15
#: More rows than two batches of a reply.
MANY = [f"{k:03d}" for k in range(1, 700)]
LEAVES = ["a plain leaf", "a chunk of a join"]
DEADLINE = RunSettings(timeout=1.0, deadline=1.0)


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    monkeypatch.setattr(inflight, "_RECHECK", 3600.0)
    monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)


class Weak(Reply):
    __slots__ = ("__weakref__",)


class Engine(ReferenceEngine):
    """An engine whose replies can be watched: ``replies`` are weak
    references to each data reply it was given."""

    def __init__(self, case, **kw):
        super().__init__(Scenario(case), Credential(TEST_KEY), **kw)
        self.replies = []
        reads_whole(self.transport)
        real = self.transport.send

        def send(request, context):
            reply = real(request, context)
            if reply.outcome != "table" or request.endpoint != "data":
                return reply
            reply = Weak(**{f: getattr(reply, f) for f in Reply.__dataclass_fields__})
            self.replies.append(weakref.ref(reply))
            return reply

        self.transport.send = send


@pytest.fixture
def make():
    made = []

    def build(case, **kw):
        e = Engine(case, **kw)
        made.append(e)
        return e

    yield build
    for e in made:
        e.close()


@pytest.fixture
def watch(monkeypatch):
    """What passed between the threads: every handle, every intake, each
    record and each post, with the thread."""

    class Seen:
        handles, intakes, completes, posts, closes = [], [], [], [], []

    seen = Seen()
    for name in ("handles", "intakes", "completes", "posts", "closes"):
        setattr(seen, name, [])
    init, intake = A.Handle.__init__, X._Intake.__init__
    complete, post, close = inflight._Attempt.complete, inflight.Mailbox.post, X._Intake.close

    def handle_init(self, *a, **kw):
        init(self, *a, **kw)
        seen.handles.append(self)

    def intake_init(self, *a, **kw):
        intake(self, *a, **kw)
        seen.intakes.append(self)

    def completed(self, outcome):
        seen.completes.append(self)
        return complete(self, outcome)

    def posted(self, generation):
        out = post(self, generation)
        seen.posts.append((self, generation, out))
        return out

    def closed(self):
        seen.closes.append((self, threading.current_thread().name))
        return close(self)

    monkeypatch.setattr(A.Handle, "__init__", handle_init)
    monkeypatch.setattr(X._Intake, "__init__", intake_init)
    monkeypatch.setattr(inflight._Attempt, "complete", completed)
    monkeypatch.setattr(inflight.Mailbox, "post", posted)
    monkeypatch.setattr(X._Intake, "close", closed)
    return seen


def _case(leaf):
    """A case whose first data request is ``leaf``'s, answered in three
    batches of rows."""
    if leaf == "a plain leaf":
        return county_case({"10": MANY, "44": ["001"]})
    return wide_case(60, {"10": MANY})


def _ended(run, clock):
    assert run.wait(WAIT), clock.held_back()
    return run


def _seen(event, clock):
    assert event.wait(WAIT), clock.held_back()


def _parked(clock, what):
    """Wait until some owner is parked for ``what``."""

    def look():
        with clock._cond:
            return any(p.state == "parked" and what in p.waits_for for p in clock._register)

    assert until(look, WAIT), clock.held_back()


def _data_send(name):
    return name.startswith("cendat-send-") and "-metadata-" not in name


def _hold_check(monkeypatch, *, batch=1, before=None):
    """Hold the first data check on its send's thread, once ``batch`` batches
    were fed (and staged): ``(held, go)``."""
    held, go, real = threading.Event(), threading.Event(), X._Intake.feed
    fed = []

    def feed(self, rows):
        real(self, rows)
        if _data_send(threading.current_thread().name) and not held.is_set():
            fed.append(1)
            if len(fed) == batch:
                if before is not None:
                    before(self)
                held.set()
                assert go.wait(WAIT)

    monkeypatch.setattr(X._Intake, "feed", feed)
    return held, go


def _nothing_left(e, seen, result):
    """Nothing is reserved, staged, armed, registered or counted, every
    handle was used once, and no reply is alive."""
    assert result._account.outstanding() == {}
    assert e.supervisor.wait_until(lambda state, acts: not [a for a in acts if a.kind != "timer"], WAIT)
    assert until(lambda: not e.clock._register, WAIT), e.clock.held_back()
    assert e._timers.entries() == ()
    assert all(h.state in ("taken", "discarded") for h in seen.handles), seen.handles
    for intake in seen.intakes:
        assert intake.body is None or intake.body.left == {} or not any(intake.body.left.values())
        assert intake.staged_bytes() == 0 and (intake.staged is None or intake.staged.segments is None or intake.committed)
    del seen.intakes[:], seen.handles[:], seen.closes[:], seen.completes[:], seen.posts[:]
    gc.collect()
    assert until(lambda: gc.collect() is not None and all(r() is None for r in e.replies), WAIT), "a reply is still alive"


def _first(result):
    return [w for w in result.coverage.work if w.work.kind == "data"][0]


# --------------------------------------------------------------------------
# Who does what
# --------------------------------------------------------------------------


@pytest.mark.parametrize("leaf", LEAVES)
def test_the_check_and_the_staging_are_the_sends_and_the_commit_and_records_the_runs(make, monkeypatch, leaf):
    who = {}

    def noted(owner, name):
        real = getattr(owner, name)

        def wrapper(*a, **kw):
            who.setdefault(name, set()).add(threading.current_thread().name.split("-")[1])
            return real(*a, **kw)

        monkeypatch.setattr(owner, name, wrapper)

    for owner, name in ((C.TableCheck, "feed"), (C.TableCheck, "verdict"), (X._Intake, "hold"), (X._Execution, "_store"),
                        (S.SegmentBuilder, "commit"), (_Context, "attempt")):
        noted(owner, name)
    case = _case(leaf)
    e = make(case)
    run = _ended(e.start(case.query), e.clock)
    assert run.state == RunState.COMPLETED
    assert who["feed"] == who["verdict"] == who["hold"] == {"send"}
    assert who["_store"] == who["commit"] == who["attempt"] == {"run"}


def test_no_check_is_given_the_run(make, monkeypatch):
    """Whatever a check closes over is a plain value: a later change of the
    run cannot reach it."""
    checks, real = [], A.Sending.__init__

    def init(self, *a, **kw):
        real(self, *a, **kw)
        checks.append((self.kind, self.check))

    monkeypatch.setattr(A.Sending, "__init__", init)
    for case in (county_case({"10": ["001"]}, geometry=True), tract_case("44", {"001": 1})):
        e = make(case)
        _ended(e.start(case.query), e.clock)
    held = {kind: [getattr(check, name) for name in check.__slots__] if isinstance(check, X._DataCheck) else
            [c.cell_contents for c in check.__closure__] for kind, check in checks if check is not None}
    assert set(held) == {"data", "geometry", "lookup"}
    for kind, cells in held.items():
        for value in cells:
            assert not isinstance(value, (X._Execution, _Context)) and type(value).__name__ != "_WorkState", (kind, value)


# --------------------------------------------------------------------------
# The wire's verdict stands, however long the check takes
# --------------------------------------------------------------------------


@pytest.mark.parametrize("leaf", LEAVES)
def test_a_slow_check_is_no_deadline_and_no_part_of_the_attempts_time(make, monkeypatch, watch, leaf):
    held, go = _hold_check(monkeypatch)
    case = _case(leaf)
    e = make(case)
    real = e.transport.send

    def send(request, context):
        reply = real(request, context)
        if request.endpoint == "data" and not held.is_set():
            e.clock.advance(0.75)  # the wire's time
        return reply

    e.transport.send = send
    try:
        run = e.start(case.query, settings=DEADLINE)
        _seen(held, e.clock)
        e.clock.advance(100.0)  # its deadline's entry falls due and wakes the run
        _parked(e.clock, "cendat-send-")
        assert not run.wait(0) and e._timers.entries() == ()
    finally:
        go.set()
    result = _ended(run, e.clock).result()
    assert run.state == RunState.COMPLETED
    (attempt,) = _first(result).attempts
    assert (attempt.outcome, attempt.seconds) == ("ok", 0.75)
    _nothing_left(e, watch, result)


@pytest.mark.parametrize("ending", ["in time", "late", "cancelled"])
def test_a_reply_whose_moment_cannot_be_read_is_not_examined_before_its_owner_has_said_when(make, monkeypatch, watch, ending):
    class Unreadable(VirtualClock):
        broken = threading.Event()
        owner_may = threading.Event()

        def monotonic(self):
            me = threading.current_thread().name
            if self.broken.is_set():
                if me.startswith("cendat-send-"):
                    raise OSError("the clock cannot be read")
                if me.startswith("cendat-run-"):
                    waiting.set()
                    assert self.owner_may.wait(WAIT)
            return super().monotonic()

    clock, waiting = Unreadable(), threading.Event()
    clock.broken, clock.owner_may = threading.Event(), threading.Event()
    case = _case("a plain leaf")
    e = make(case, clock=clock)
    real = e.transport.send

    def send(request, context):
        reply = real(request, context)
        if request.endpoint == "data" and not clock.broken.is_set():
            if ending == "late":
                clock.advance(5.0)
            clock.broken.set()
        return reply

    e.transport.send = send
    run = e.start(case.query, settings=RunSettings(timeout=1.0, deadline=1.0, retries=0))
    try:
        _seen(waiting, clock)  # the run was woken to read the clock, and has not
        assert watch.intakes == []
        if ending == "cancelled":
            run.cancel()
    finally:
        clock.owner_may.set()
        until(lambda: watch.intakes or run.wait(0), WAIT)
        clock.broken.clear()
    result = _ended(run, clock).result()
    first = _first(result)
    if ending == "in time":
        assert first.attempts[0].outcome == "ok"
    elif ending == "late":
        assert [(a.outcome, a.kind, a.bytes) for a in first.attempts] == [("retryable", "connection_error", None)]
    else:
        assert run.state == RunState.CANCELLED and [(a.outcome, a.status) for a in first.attempts] == [("cancelled", 200)]
    _nothing_left(e, watch, result)


# --------------------------------------------------------------------------
# Every way out of the send's thread ends in one finding
# --------------------------------------------------------------------------

WAYS_OUT = {
    # what happens: (the finding of the first data reply, the work's state, its attempts)
    "passes": ("passed", "answered", ["ok"]),
    "no content": ("passed", "empty", ["empty"]),
    "the wire failed": ("unchecked", "failed", ["fatal"]),
    "over the ceiling": ("unchecked", "limit_exceeded", ["fatal"]),
    "a problem": ("problem", "failed", ["fatal"]),
    "a problem to retry": ("problem", "answered", ["retryable", "ok"]),
    "no room for the body": ("passed", "limit_exceeded", ["ok"]),
    "no room for the rows": ("passed", "limit_exceeded", ["ok"]),
    "raises": ("raised", "failed", ["fatal"]),
    "cancelled": ("stopped", "cancelled", ["cancelled"]),
    "raised before the send": (None, "failed", ["fatal"]),
    "raised by the send": (None, "failed", ["fatal"]),
}


#: A chunk's rows are not stored (its join's are): no limit refuses them.
@pytest.mark.parametrize("way, leaf", [(way, leaf) for way in WAYS_OUT for leaf in LEAVES
                                       if (way, leaf) != ("no room for the rows", LEAVES[1])])
def test_every_way_out_records_once_posts_once_and_leaves_nothing(make, monkeypatch, watch, way, leaf):
    case, settings = _case(leaf), RunSettings(retries=1)
    runs, ready, findings = [], threading.Event(), []
    if way == "no content":
        case.on("data", Empty())
    elif way == "the wire failed":
        case.on("data", Fatal())
    elif way.startswith("a problem"):
        kind = "malformed_reply" if way.endswith("retry") else "schema_mismatch"
        verdict, first = C.TableCheck.verdict, []

        def wrong(self):
            if not first:
                first.append(1)
                return C.ReplyProblem(kind, "It is wrong.")
            return verdict(self)

        monkeypatch.setattr(C.TableCheck, "verdict", wrong)
    elif way in ("raises", "cancelled"):

        def act(intake):
            assert intake.account.outstanding().get("bytes_in_flight", 0) > 0
            if way == "raises":
                raise MemoryError("injected")
            assert ready.wait(WAIT)
            runs[0].cancel()

        held, go = _hold_check(monkeypatch, before=act)
        go.set()
    elif way == "raised before the send":
        observe = A._Call.observe

        def breaks(self):
            if self.what[0] == "data":
                raise MemoryError("injected")
            observe(self)

        monkeypatch.setattr(A._Call, "observe", breaks)
    e = make(case)
    real_send, real_examine = e.transport.send, A._Call.examine
    if way == "raised by the send":
        e.transport.send = lambda request, context: (_ for _ in ()).throw(MemoryError("injected")) if (
            request.endpoint == "data") else real_send(request, context)
    if way in ("over the ceiling", "no room for the body", "no room for the rows"):
        settings = RunSettings(retries=1, budgets={
            "over the ceiling": Budgets(reply_bytes=100), "no room for the body": Budgets(bytes_in_flight=100),
            "no room for the rows": Budgets(rows=300)}[way])

    def examine(self, *a, **kw):
        found = real_examine(self, *a, **kw)
        if self.context.trace.kind == "data":
            findings.append(found.state)
        return found

    monkeypatch.setattr(A._Call, "examine", examine)
    runs.append(e.start(case.query, settings=settings))
    ready.set()
    result = _ended(runs[0], e.clock).result()
    finding, state, outcomes = WAYS_OUT[way]
    assert findings[:1] == ([finding] if finding else [])
    first = _first(result)
    assert (first.state, [a.outcome for a in first.attempts]) == (state, outcomes)
    if way == "cancelled":
        assert first.attempts[0].status == 200 and first.attempts[0].bytes > 0 and first.attempts[0].rows is None
    assert len({id(a) for a in watch.completes}) == len(watch.completes), "an attempt's completion was recorded twice"
    generations = [(id(box), g) for box, g, _ in watch.posts]
    assert len(set(generations)) == len(generations), "an attempt was posted twice"
    _nothing_left(e, watch, result)


def test_an_attempts_completion_is_recorded_once():
    attempt = inflight._Attempt(inflight.AttemptCancel(None), VirtualClock(), 1.0)
    attempt.complete(("reply", "first"))
    with pytest.raises(RuntimeError, match="once"):
        attempt.complete(("reply", "second"))
    assert attempt.decide(0.0) == ("reply", "first")


# --------------------------------------------------------------------------
# A cancel during the check
# --------------------------------------------------------------------------


@pytest.mark.parametrize("leaf", LEAVES)
def test_a_cancel_waits_for_the_check_to_stop_at_its_next_batch_and_records_the_reply(make, monkeypatch, watch, leaf):
    held, go = _hold_check(monkeypatch)
    case, events = _case(leaf), []
    e = make(case)
    try:
        run = e.start(case.query, on_event=events.append)
        _seen(held, e.clock)
        run.cancel()
        _parked(e.clock, "cendat-send-")
        fed = watch.intakes[0].n_rows
        assert not run.wait(0) and watch.intakes[0].account.outstanding()["bytes_in_flight"] > 0
    finally:
        go.set()
    result = _ended(run, e.clock).result()
    first = _first(result)
    assert run.state == RunState.CANCELLED and first.state == "cancelled"
    size = first.attempts[0].bytes
    assert [(a.outcome, a.status, a.rows, a.kind) for a in first.attempts] == [("cancelled", 200, None, None)] and size > 0
    assert first.failure.status == 200 and first.failure.attempts == 1
    assert watch.intakes[0].n_rows == fed > 0, "the check went on after its next checkpoint"
    assert run._core.dispatcher.join(WAIT)
    (told,) = [x for x in events if isinstance(x, AttemptFinished)]
    assert (told.outcome, told.status, told.bytes, told.rows) == ("cancelled", 200, size, None)
    assert [x for x in events if isinstance(x, Progress)][-1].bytes == size
    _nothing_left(e, watch, result)


def test_a_check_done_before_it_met_the_cancel_still_settles_its_work(make, monkeypatch, watch):
    """The cancel comes after the last batch: the check has no checkpoint
    left, so what it found is taken, as any reply recorded before a cancel."""
    held, go = _hold_check(monkeypatch)
    case = county_case({"10": ["001"], "44": ["001"]})
    e = make(case)
    try:
        run = e.start(case.query)
        _seen(held, e.clock)
        run.cancel()
        _parked(e.clock, "cendat-send-")
        assert "to stop" not in e.clock.held_back() and not run.wait(0)
    finally:
        go.set()
    result = _ended(run, e.clock).result()
    first, second = result.coverage.work
    assert run.state == RunState.CANCELLED and result[0].n_rows == 1
    assert (first.state, [a.outcome for a in first.attempts]) == ("answered", ["ok"])
    assert (second.state, second.attempts) == ("cancelled", ()) and watch.handles[0].state == "taken"
    _nothing_left(e, watch, result)


def test_close_does_not_wait_for_a_check_longer_than_it_was_told_and_names_it(make, monkeypatch, watch):
    held, go = _hold_check(monkeypatch)
    case = _case("a plain leaf")
    e = make(case)
    try:
        run = e.start(case.query)
        _seen(held, e.clock)
        left = e.close(0.0)
        assert f"cendat-run-{run.id}" in left and any(n.startswith(f"cendat-send-{run.id}-w") for n in left)
    finally:
        go.set()
    result = _ended(run, e.clock).result()
    assert run.state == RunState.CANCELLED and e.close(WAIT) == ()
    assert result._account.outstanding() == {}


# --------------------------------------------------------------------------
# Found is not posted: one owner on each side of the post
# --------------------------------------------------------------------------


class Interrupt(BaseException):
    pass


@pytest.mark.parametrize("leaf", LEAVES)
@pytest.mark.parametrize("other", ["a deadline", "a look", "a stop", "a failed launch"])
@pytest.mark.parametrize("side", ["before the post is accepted", "after"])
def test_what_was_found_has_one_owner_on_each_side_of_its_post(make, monkeypatch, watch, side, other, leaf):
    paused, go, boxes = threading.Event(), threading.Event(), []
    post = inflight.Mailbox.post

    def posting(self, generation):
        mine = _data_send(threading.current_thread().name) and not paused.is_set()
        if mine:
            boxes.append(self)
            if other == "a stop":
                assert clock.armed.wait(WAIT)  # its owner looked before there was anything to take
        if mine and side != "after":
            paused.set()
            assert go.wait(WAIT)
        out = post(self, generation)
        if mine and side == "after":
            paused.set()
            assert go.wait(WAIT)
        return out

    monkeypatch.setattr(inflight.Mailbox, "post", posting)
    real_thread, launched = threading.Thread, []

    class Interrupted(real_thread):
        def start(self):
            super().start()
            if other == "a failed launch" and _data_send(self.name) and not launched:
                launched.append(self.name)
                assert paused.wait(WAIT)
                raise Interrupt()

    monkeypatch.setattr(threading, "Thread", Interrupted)

    class Breaks(VirtualClock):
        broken = threading.Event()

        def monotonic(self):
            if self.broken.is_set() and threading.current_thread().name.startswith("cendat-run-"):
                self.broken.clear()
                raise OSError("the clock cannot be read")
            return super().monotonic()

    clock = Breaks()
    clock.broken, clock.armed = threading.Event(), threading.Event()
    if other == "a stop":
        # The owner meets an error of its own while the finding is on its way.
        monkeypatch.setattr(inflight.Mailbox, "_waiting_for", _breaking(inflight.Mailbox._waiting_for, clock))
    case = _case(leaf)
    e = make(case, clock=clock)
    try:
        run = e.start(case.query, settings=DEADLINE)
        _seen(paused, clock)
        handle = watch.handles[0]  # the run may already be at its next work
        if other == "a deadline":
            clock.advance(100.0)
        elif other in ("a look", "a stop"):
            if side != "after":
                _parked(clock, "cendat-send-")  # it has looked once; this makes it look again
            boxes[0].wake.set()
        if side != "after":
            _parked(clock, "to stop" if other in ("a stop", "a failed launch") else "cendat-send-")
            assert handle.state == "offered" and not run.wait(0)
        else:
            assert until(lambda: handle.state != "offered", WAIT), clock.held_back()
    finally:
        go.set()
    result = _ended(run, clock).result()
    first = _first(result)
    if other in ("a stop", "a failed launch"):
        assert handle.state == "discarded" and first.state == "failed"
        assert [(a.outcome, a.kind) for a in first.attempts] == [("fatal", "exception")]
        assert "already" not in first.failure.reason
    else:
        assert handle.state == "taken" and first.state == "answered" and [a.outcome for a in first.attempts] == ["ok"]
    _nothing_left(e, watch, result)


def _breaking(real, clock):
    """The owner parks as it does, with a data send out; its next reading of
    the clock fails."""

    def waiting_for(self):
        if any(_data_send(out.activity.name) for out in self._out.values()) and not clock.armed.is_set():
            clock.broken.set()
            clock.armed.set()
        return real(self)

    return waiting_for


@pytest.mark.parametrize("kind", ["data", "lookup", "geometry"])
def test_a_finding_nobody_takes_is_dropped_as_its_kind_needs(make, monkeypatch, watch, kind):
    """Only a data reply's check holds storage; the others hold their reply."""
    case = tract_case("44", {"001": 2}) if kind == "lookup" else county_case({"10": ["001"]}, geometry=kind == "geometry")
    real, stopped, size = inflight.Mailbox.next, [], []

    def next_(self):
        for out in self._out.values():
            if out.item.kind == kind and not stopped:
                assert until(lambda: out.attempt.posted, WAIT)
                stopped.append(out.attempt.outcome[1])
                size.append(stopped[0].bytes)
                raise MemoryError("injected")
        return real(self)

    monkeypatch.setattr(inflight.Mailbox, "next", next_)
    e, events = make(case), []
    run = _ended(e.start(case.query, on_event=events.append), e.clock)
    (found,) = stopped
    assert found.state == "passed" and found.handle.state == "discarded" and found.handle._value is None
    assert run._core.dispatcher.join(WAIT)
    if kind == "lookup":
        assert run.state == RunState.FAILED  # an internal error before there is a plan
    else:
        result = run.result()
        assert result._account.outstanding() == {} and size[0] > 0
    assert e.supervisor.wait_until(lambda state, acts: not [a for a in acts if a.kind != "timer"], WAIT)


def test_a_handle_is_used_once_and_says_which_was_used_twice():
    dropped = []
    taken, discarded = A.Handle("send 1", "rows", dropped.append), A.Handle("send 2", "rows", dropped.append)
    assert taken.take() == "rows"
    discarded.discard()
    assert dropped == ["rows"]
    for handle, was in ((taken, "taken"), (discarded, "discarded")):
        for act in (handle.take, handle.discard):
            with pytest.raises(_Internal, match=f"{handle.name}.*already {was}"):
                act()
    assert dropped == ["rows"]


# --------------------------------------------------------------------------
# An owner that stops by an error of its own
# --------------------------------------------------------------------------


def _recovery(monkeypatch, make, watch, leaf, late):
    """A run whose own error meets a check holding staged rows on its send's
    thread, ``late`` the thread held longer; what it came to."""
    if leaf == "a plain leaf":
        case, nth = county_case({"01": ["001"], "10": MANY, "44": ["001"]}), 2  # one leaf is settled before
    else:
        case, nth = wide_case(110, {"10": MANY}), 3  # two chunks have arrived
    feeds, order, boxes = [], [], []
    held, go, told, owner_go = (threading.Event() for _ in range(4))
    feed, detach, keep = X._Intake.feed, inflight.Mailbox._detach, X._Execution._keep_arrived_chunks
    real_next = inflight.Mailbox.next

    def feeding(self, rows):
        feed(self, rows)
        if _data_send(threading.current_thread().name):
            if self not in feeds:
                feeds.append(self)
            if len(feeds) == nth and not held.is_set():
                held.set()
                assert go.wait(WAIT)

    def detaching(self, out):
        ended = detach(self, out)
        order.append("told")
        told.set()
        if late == "the run's thread":
            assert owner_go.wait(WAIT)
        return ended

    def keeping(self):
        account = self.account
        order.append(("recovers", account.reserved("rows"), account.reserved("retained_bytes"),
                      feeds[-1].body.left if feeds[-1].body is not None else {}))
        return keep(self)

    def next_(self):
        boxes.append(self)
        return real_next(self)

    class Breaks(VirtualClock):
        def monotonic(self):
            if held.is_set() and not order and threading.current_thread().name.startswith("cendat-run-"):
                order.append("error")
                raise OSError("the clock cannot be read")
            return super().monotonic()

    with monkeypatch.context() as mp:
        mp.setattr(X._Intake, "feed", feeding)
        mp.setattr(inflight.Mailbox, "_detach", detaching)
        mp.setattr(inflight.Mailbox, "next", next_)
        mp.setattr(X._Execution, "_keep_arrived_chunks", keeping)
        e = make(case, clock=Breaks())
        try:
            run = e.start(case.query, settings=RunSettings(max_workers=1))
            _seen(held, e.clock)
            boxes[-1].wake.set()  # a look, which reads the clock
            _seen(told, e.clock)
            if late == "the run's thread":
                go.set()
                assert until(lambda: feeds[-1].staged is None or feeds[-1].staged.segments is None, WAIT)
            else:
                _parked(e.clock, "to stop")
            assert order == ["error", "told"] and not run.wait(0)
        finally:
            go.set()
            owner_go.set()
        result = _ended(run, e.clock).result()
    account = result._account
    facts = {
        "order": [x if isinstance(x, str) else (x[0], x[1], x[2], sum(x[3].values())) for x in order],
        "work": [(w.work.id, w.state, [a.outcome for a in w.attempts]) for w in result.coverage.work],
        "held": (result.retained_bytes, result.held_bytes, account.used("rows"), account.used("retained_bytes")),
        "kept": ([f.work_id for f in result[0].fragments], result[0].n_rows),
    }
    boxes.clear()
    feeds.clear()
    _nothing_left(e, watch, result)
    return facts


@pytest.mark.parametrize("leaf", LEAVES)
def test_an_owner_recovers_only_once_a_check_has_given_back_what_it_held(monkeypatch, make, watch, leaf):
    """Whichever side is slower, recovery starts from an account that holds
    nothing of the check, and ends in the same result."""
    slow_send = _recovery(monkeypatch, make, watch, leaf, "the send's thread")
    slow_run = _recovery(monkeypatch, make, watch, leaf, "the run's thread")
    assert slow_send == slow_run
    assert slow_send["order"] == ["error", "told", ("recovers", 0, 0, 0)]
    states = [state for _, state, _ in slow_send["work"]]
    if leaf == "a plain leaf":
        assert states == ["answered", "failed", "not_attempted"] and slow_send["kept"] == ([], 1)
    else:
        assert states[:3] == ["answered", "answered", "failed"] and len(slow_send["kept"][0]) == 2


# --------------------------------------------------------------------------
# What results hold is what they held when one thread did it all
# --------------------------------------------------------------------------

#: ``retained_bytes`` and ``held_bytes`` of results, measured with the checks
#: and the staging on the run's own thread.
HELD = {
    "counties": (43888, 53180),
    "tracts": (35460, 46813),
    "chunks": (370156, 415537),
    "boundaries": (4912, 16876),
}


def _held_cases():
    return {
        "counties": county_case({"10": MANY, "44": ["001", "003"]}),
        "tracts": tract_case("44", {"001": 700, "003": 40}),
        "chunks": wide_case(110, {"10": MANY}),
        "boundaries": county_case({"10": ["001", "003"], "44": ["001"]}, geometry=True),
    }


@pytest.mark.parametrize("name", ["counties", "tracts", "chunks", "boundaries"])
def test_what_a_result_holds_does_not_depend_on_where_its_replies_were_checked(make, name):
    case = _held_cases()[name]
    e = make(case)
    result = _ended(e.start(case.query), e.clock).result()
    assert result.complete and (result.retained_bytes, result.held_bytes) == HELD[name]


# --------------------------------------------------------------------------
# Long checks step
# --------------------------------------------------------------------------


def _stops(work):
    """Whether ``work()`` is stopped by a cancelled pacer."""
    from cendat.contracts import OperationCancelled

    token = CancelToken()
    token.cancel()
    try:
        with S.Pacer(token).installed():
            work()
    except OperationCancelled:
        return True
    return False


@pytest.mark.parametrize("n, stops", [(C.PACE_LONG, False), (C.PACE_LONG + 1, True)])
def test_long_checks_have_a_checkpoint_and_short_ones_none(n, stops):
    product = ProductRef(dataset="acs/acs5", vintage=2023)
    from cendat.contracts import ALL

    rows = [(f"{k // 1000:03d}", f"{k:06d}") for k in range(n)]
    request = Request(endpoint="data", product=product, get=("tract",), for_=("tract", ALL), in_=(("county", ALL),))
    assert _stops(lambda: C.check_lookup(("county", "tract"), rows, request)) is stops
    check = C.TableCheck(("county", "tract"), C.ReplyExpectation(columns=("county", "tract"), level="tract",
                                                                 parents=("county",), one_per_place=True))
    check.feed(rows)
    assert _stops(check.verdict) is stops


@pytest.mark.parametrize("n, stops", [(X.PACE_FEATURES, False), (X.PACE_FEATURES + 1, True)])
def test_a_long_boundary_reply_has_a_checkpoint_and_a_short_one_none(n, stops):
    document = {"features": [{"properties": {"GEOID": str(k)}, "geometry": None} for k in range(n)]}
    assert _stops(lambda: X._boundary_pairs(document, None)) is stops


def test_reading_the_rows_again_steps_as_reading_them_first_did(monkeypatch):
    """Two rows with one hash are told apart by reading the table again."""
    table = ReplyTable(header=("county",), rows=[("001",), ("001",)])
    token, made = CancelToken(), []
    check = _data_check_of(table, made)
    real = C.TableCheck._place_twice

    def cancel_then(self):
        token.cancel()
        return real(self)

    monkeypatch.setattr(C.TableCheck, "_place_twice", cancel_then)
    reply = Reply(outcome="table", status=200, bytes=20, table=table)
    from cendat.contracts import OperationCancelled

    with S.Pacer(token).installed(), pytest.raises(OperationCancelled):
        check(reply)
    assert made[0].outstanding() == {}


def _data_check_of(table, made):
    from cendat.engine.budget import Account

    case = county_case({"10": ["001"]})
    e = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    plan = e.plan(case.query)
    e.close()
    made.append(Account())
    return X._DataCheck(account=made[0], columns=(), level="county",
                        expectation=C.ReplyExpectation(columns=("county",), level="county", one_per_place=True),
                        p=plan.partitions[0], work=plan.work[0], stores=False, no_content=[])
