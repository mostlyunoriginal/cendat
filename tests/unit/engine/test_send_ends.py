"""However the send of a reply that is read as it arrives ends, what was staged of
it is given back once: by whoever took it, or by the end of the send itself."""

import threading

import pytest

from cendat.contracts import RunSettings, RunState
from cendat.engine import attempts as A
from cendat.engine import clock as clock_module
from cendat.engine import execute as X
from cendat.engine import inflight
from cendat.engine import store as S
from cendat.testing import scenario_transport as kit
from cendat.testing.transport import take_in

from .catalog_support import until
from .test_streams import LONG, longer
from .window_kit import STATES, WAIT, Bench

OWN_WIDTH = True
ONE, TWO, THREE = STATES[:3]


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    monkeypatch.setattr(inflight, "_RECHECK", 3600.0)
    monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)


@pytest.fixture(params=["at once", "as it arrives"])
def path(request, monkeypatch):
    """The reply with many rows is a short one, or a longer one."""
    monkeypatch.setattr(A, "SHORT", 64 * 1024 if request.param == "at once" else 0)
    return request.param


class Watch:
    """The one reply with many rows: what happens to it, and what was made and
    given back for it."""

    def __init__(self, monkeypatch, path):
        self.run = self.engine = None
        self.done = 0
        self.made, self.closed, self.discarded = [], [], []
        init, close, discard = S.ProvisionalStore.__init__, X._Arriving.close, S.ProvisionalStore.discard
        monkeypatch.setattr(S.ProvisionalStore, "__init__", lambda s, *a, **kw: self.made.append(s) or init(s, *a, **kw))
        monkeypatch.setattr(X._Arriving, "close", lambda i: self.closed.append(i) or close(i))
        monkeypatch.setattr(S.ProvisionalStore, "discard", lambda s: self.discarded.append(s) or discard(s))
        self.before = lambda context, kw: None
        self.after = lambda context, reply: None
        monkeypatch.setattr(kit, "take_in", self.take_in)

    def take_in(self, context, **kw):
        if self.done or len(kw["body"]) < 10_000:
            return take_in(context, **kw)
        self.done = 1
        self.before(context, kw)
        reply = take_in(context, **kw)
        self.after(context, reply)
        return reply

    def mine(self):
        """How often each store and each intake with many rows was let go."""
        stores = {id(s): sum(x is s for x in self.discarded) for s in self.discarded}
        intakes = {id(i): sum(x is i for x in self.closed) for i in self.closed}
        return stores, intakes


@pytest.fixture
def watch(monkeypatch, path):
    return Watch(monkeypatch, path)


@pytest.fixture
def bench():
    made = []

    def make(rows=LONG):
        b = Bench(longer(TWO, rows=rows, n=3))
        b.engine.transport.piece = 512
        made.append(b)
        return b

    yield make
    for b in made:
        b.close()


def let_go_once(b, got, watch):
    assert until(lambda: got._account.outstanding() == {}, WAIT), got._account.outstanding()
    assert until(lambda: b.engine.supervisor.grants.bytes.total == 0, WAIT)
    stores, intakes = watch.mine()
    assert stores and set(stores.values()) == {1} and set(intakes.values()) == {1}, (stores, intakes)
    assert set(stores) == set(map(id, watch.made))  # every one that was made
    assert got._account.used("retained_bytes") == got.retained_bytes and got._account.used("rows") == got[0].n_rows


def gives(context, kw, path):
    """Half of the reply is given to its receiver; of one that is read at once,
    which stages nothing before its end, all, and its end."""
    r = context.decoding.receive(kw["status"], kw["headers"], url_bytes=0, batched=False, now=None)
    body = kw["body"]
    for at in range(0, len(body) if path == "at once" else len(body) // 2, 512):
        assert r.take(body[at:at + 512]) is None
        r.reading()
    if path == "at once":
        assert r.finish(0.0).outcome == "table"
    return r


def second(got):
    return next(w for w in got.coverage.work if w.work.id == "w000002")


@pytest.mark.parametrize("workers", [1, 2])
def test_a_transport_that_raises_after_it_gave_pieces(bench, watch, workers, path):
    def broken(context, kw):
        gives(context, kw, path)
        raise RuntimeError("the transport broke")

    watch.before = broken
    b = bench()
    got = b.ended(b.start(settings=RunSettings(max_workers=workers, retries=2)))
    assert second(got).state == "failed" and second(got).failure.kind == "exception" and len(second(got).attempts) == 1
    assert got[0].n_rows == 1  # what was in before it
    let_go_once(b, got, watch)


@pytest.mark.parametrize("workers", [1, 2])
def test_a_run_cancelled_between_the_verdict_and_the_transports_return(bench, watch, workers):
    b = bench()
    watch.after = lambda context, reply: watch.run.cancel()
    watch.run = b.start(settings=RunSettings(max_workers=workers))
    got = b.ended(watch.run)
    assert watch.run.state == RunState.CANCELLED and second(got).state == "cancelled"
    assert 1 <= got[0].n_rows <= workers  # what was in before it, and maybe beside it
    let_go_once(b, got, watch)


@pytest.mark.parametrize("error", [RuntimeError("the check broke"), MemoryError()], ids=["an error", "no memory"])
def test_a_check_that_raises_in_the_verdict(bench, watch, monkeypatch, error):
    arrived = X._DataCheck.arrived

    def fails(self, reply, intake, over):
        if intake is not None and intake.n_rows > 1:
            raise error
        return arrived(self, reply, intake, over)

    monkeypatch.setattr(X._DataCheck, "arrived", fails)
    b = bench()
    got = b.ended(b.start(settings=RunSettings(max_workers=1)))
    assert second(got).state == "failed" and second(got).failure.kind == "exception" and got[0].n_rows == 1
    let_go_once(b, got, watch)


def test_a_reply_recorded_after_its_deadline(bench, watch, monkeypatch):
    """Whole, and read; but the moment on record is past the time there was."""
    complete, late = inflight._Attempt.complete, []

    def completes(self, outcome):
        if watch.done and not late:
            late.append(1)
            self.deadline = self.arrived_at - 1.0
        return complete(self, outcome)

    monkeypatch.setattr(inflight._Attempt, "complete", completes)
    b = bench()
    got = b.ended(b.start(settings=RunSettings(max_workers=1, retries=0, deadline=60.0, timeout=60.0)))
    one = second(got)
    assert one.state == "failed" and one.failure.kind == "connection_error" and [a.outcome for a in one.attempts] == ["retryable"]
    assert got[0].n_rows == 2  # the works before and after it
    let_go_once(b, got, watch)


@pytest.mark.parametrize("how", ["a cancel", "a close"])
def test_an_attempt_that_was_given_up_while_its_thread_was_in_the_verdict(bench, watch, monkeypatch, how):
    """The run ends without it. What it held goes as its thread ends."""
    inside, go = threading.Event(), threading.Event()
    finish = A.Arrival.finish

    def finishing(self, seconds):
        reply = finish(self, seconds)
        if self.received > 10_000 and not inside.is_set():
            inside.set()
            assert go.wait(WAIT)
        return reply

    monkeypatch.setattr(A.Arrival, "finish", finishing)
    b = bench()
    run = b.start(settings=RunSettings(max_workers=1))
    assert inside.wait(WAIT)
    closer = None
    if how == "a cancel":
        run.cancel()
    else:
        closer = threading.Thread(target=b.engine.close, args=(WAIT,))
        closer.start()
    try:
        assert run.wait(WAIT)
        got = run.result()
        assert got._account.outstanding() != {}  # still charged: its thread has it
    finally:
        go.set()
    if closer is not None:
        closer.join(WAIT)
    assert got[0].n_rows == 1 and second(got).state in ("cancelled", "not_attempted")
    let_go_once(b, got, watch)


@pytest.mark.parametrize("what", ["the transport raises", "the check raises"])
def test_the_engine_closes_while_a_send_is_ending_by_an_error(bench, watch, monkeypatch, path, what):
    """The close has begun, and waits for this very send, when the error comes."""
    closer, left = [], []

    def closing():
        thread = threading.Thread(target=lambda: left.append(b.engine.close(WAIT)))
        closer.append(thread)
        thread.start()
        assert until(lambda: b.engine.supervisor.state != "open", WAIT)

    def broken(context, kw):
        gives(context, kw, path)
        closing()
        raise RuntimeError("the transport broke")

    arrived = X._DataCheck.arrived

    def fails(self, reply, intake, over):
        if intake is None or intake.n_rows == 1:
            return arrived(self, reply, intake, over)
        closing()
        raise RuntimeError("the check broke")

    if what == "the transport raises":
        watch.before = broken
    else:
        monkeypatch.setattr(X._DataCheck, "arrived", fails)
    b = bench()
    run = b.start(settings=RunSettings(max_workers=1))
    assert run.wait(WAIT)
    closer[0].join(WAIT)
    assert left == [()]  # nothing of the engine's is left
    got = run.result()
    assert got[0].n_rows == 1 and second(got).state in ("failed", "cancelled")
    let_go_once(b, got, watch)


def test_a_post_that_is_refused_after_the_reply_was_examined(bench, watch, monkeypatch):
    """Its owner stopped, by an error of its own, while the thread had only the
    post left to do."""
    post, stop = inflight.Mailbox.post, inflight.Mailbox._detach
    stopping, refused = threading.Event(), []

    def posting(self, generation):
        if not watch.done or refused:
            return post(self, generation)
        self.call_owner(object())
        assert stopping.wait(WAIT)
        refused.append(post(self, generation))
        return refused[-1]

    def detaching(self, out):
        try:
            return stop(self, out)
        finally:
            if watch.done:
                stopping.set()

    def breaks(self):
        raise MemoryError("the owner broke")

    monkeypatch.setattr(inflight.Mailbox, "post", posting)
    monkeypatch.setattr(inflight.Mailbox, "_detach", detaching)
    real = X._Execution._make_way
    monkeypatch.setattr(X._Execution, "_make_way", lambda self: breaks(self) if watch.done else real(self))
    b = bench()
    run = b.start(settings=RunSettings(max_workers=1))
    assert run.wait(WAIT)
    assert refused == [False]
    got = run.result()
    assert got[0].n_rows == 1
    let_go_once(b, got, watch)


@pytest.mark.parametrize("what", ["take", "finish"])
@pytest.mark.parametrize("given", [False, True], ids=["nothing given", "some given"])
def test_a_receiver_whose_send_has_ended_takes_nothing_in(bench, watch, path, what, given):
    """A transport that keeps it, and goes on giving."""
    kept = []

    def broken(context, kw):
        r = gives(context, kw, path) if given else context.decoding.receive(kw["status"], kw["headers"], url_bytes=0, batched=False,
                                                                             now=None)
        kept.append((r, kw["body"]))
        raise RuntimeError("the transport broke")

    watch.before = broken
    b = bench()
    got = b.ended(b.start(settings=RunSettings(max_workers=1, retries=0)))
    r, body = kept[0]
    let_go_once(b, got, watch)
    before = len(watch.made)
    assert before == 1 + given  # the work before it, and its own if it had begun one (the error ends the run)
    assert (r.take(body[:5000]) == "cancelled") if what == "take" else (r.finish(0.0) is None)
    assert len(watch.made) == before  # it makes no other
    let_go_once(b, got, watch)
