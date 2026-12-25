"""A data reply that is read as it arrives, over the real transport: the time it
may take, the work done between two reads, what ends it from either side, and
what is flushed before anything of it is used."""

import dataclasses
import gzip
import json
import random
import string
import sys
import threading
import time
import zlib
from types import SimpleNamespace

import pytest

from cendat.contracts import AttemptFinished, Budgets, EngineSettings, PlanLimitError, Reply, RetryScheduled, RunSettings, RunState
from cendat.contracts.transport import UNTHROTTLED
from cendat.engine import Credential, HttpTransport
from cendat.engine import attempts as A
from cendat.engine import clock as clock_module
from cendat.engine import http as http_module
from cendat.engine import inflight, permit
from cendat.engine import store as S
from cendat.engine.budget import Account
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario, county_case

from .big_tables import header_of
from .catalog_support import until
from .test_http_reading import Serving, Wire
from .window_kit import STATES, WAIT

OWN_WIDTH = True
K, M = 2**10, 2**20
GZIP = [("Content-Encoding", "gzip")]


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    monkeypatch.setattr(inflight, "_RECHECK", 3600.0)
    monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)


class OverHttp:
    """Data requests go through the real transport to ``body(request)``: a pair
    of headers and a :class:`Wire`, one a send; anything else is answered by a
    stand-in."""

    def __init__(self, clock, body):
        self.clock, self.body = clock, body
        self.sends, self.replies = 0, []
        self._making = threading.Lock()
        self._local = threading.local()
        self.http = HttpTransport(clock=clock, adapter=lambda origin: self)

    # -- the adapter the real transport is mounted on --

    def __call__(self):  # pragma: no cover - requests never calls an adapter
        raise AssertionError

    def close(self):
        pass

    def adapter_send(self, request, **kw):
        headers, wire = self._local.answer
        return Serving(200, headers, lambda: wire).send(request, **kw)

    def send(self, request, context=None, **kw):
        if context is None:
            return self.adapter_send(request, **kw)
        if request.endpoint != "data":
            return Reply(outcome="document", status=200, document={"fips": []})
        with self._making:
            self.sends += 1
            self._local.answer = self.body(request)
        reply = self.http.send(request, context)
        self.replies.append(reply)
        return reply

    def on_throttle(self, callback):
        return lambda: None

    def throttle(self, host):
        return UNTHROTTLED


def table(request, rows):
    """The service's answer to a request for the counties of one state."""
    header = header_of(request)
    state = request.in_[0][1][0]
    where = {"state": state}
    out = []
    for n in range(rows):
        county = f"{n:06d}"
        out.append([where.get(h) or (county if h == "county" else f"0500000US{state}{county}" if h == "GEO_ID" else str(n)) for h in header])
    return json.dumps([header, *out], separators=(",", ":")).encode()


class Rig:
    def __init__(self, body, *, states=1, clock=None):
        self.clock = clock if clock is not None else VirtualClock()
        self.case = county_case({s: ["001"] for s in STATES[:states]}, geoids=False, names=False)
        self.transport = OverHttp(self.clock, body)
        self.engine = ReferenceEngine(Scenario(self.case), Credential(TEST_KEY), clock=self.clock, transport=self.transport)
        self.events = []

    def start(self, **settings):
        self.run = self.engine.start(self.case.query, settings=RunSettings(**settings), on_event=self.events.append)
        return self.run

    def ended(self):
        assert self.run.wait(WAIT), self.clock.held_back()
        assert self.run._core.dispatcher.join(WAIT)
        return self.run.result()

    def first(self, got):
        return [w for w in got.coverage.work if w.work.kind == "data"][0]


@pytest.fixture
def rig():
    made = []

    def make(body, **kw):
        made.append(Rig(body, **kw))
        return made[-1]

    yield make
    for r in made:
        r.engine.close()


def held_flush(monkeypatch, nth=2):
    """Hold the ``nth`` flush of a store: ``(held, go)``."""
    held, go, count, real = threading.Event(), threading.Event(), [], S.ProvisionalStore.flush

    def flush(self):
        count.append(1)
        if len(count) == nth:
            held.set()
            assert go.wait(WAIT)
        return real(self)

    monkeypatch.setattr(S.ProvisionalStore, "flush", flush)
    return held, go


# --------------------------------------------------------------------------
# The time it may take
# --------------------------------------------------------------------------


@pytest.mark.parametrize("behind", [False, True], ids=["read as it arrives", "read whole"])
def test_a_reply_that_keeps_coming_is_not_cut_by_the_default_deadline(rig, behind):
    """1 KiB a second for longer than the deadline nobody gave."""

    def body(request):
        rows = 14_000 if request.in_[0][1] == (STATES[1],) else 3
        data = table(request, rows)
        assert rows == 3 or len(data) > 400 * K
        return [], Wire(data, piece=K, clock=r.clock, step=1.0 / K)

    r = rig(body, states=2)
    if behind:
        real = A._go  # the second is sent as one that stands behind another is

        def go(ctx, sending, *a):
            head, ctx.mailbox.head = ctx.mailbox.head, None if sending.data and sending.ws.work.id == "w000002" else ctx.mailbox.head
            try:
                return real(ctx, sending, *a)
            finally:
                ctx.mailbox.head = head

        A._go = go
    try:
        r.start(max_workers=1, retries=0)
        got = r.ended()
    finally:
        if behind:
            A._go = real
    assert got.complete and got[0].n_rows == 14_003 and r.clock.monotonic() > 400


def test_a_deadline_that_was_given_covers_the_whole_transfer(rig):
    r = rig(lambda request: ([], Wire(table(request, 12_000), piece=K, clock=r.clock, step=1.0 / K)))
    r.start(max_workers=1, retries=0, deadline=300.0)
    got = r.ended()
    (attempt,) = r.first(got).attempts
    assert (attempt.outcome, attempt.kind) == ("retryable", "connection_error") and got[0].n_rows == 0
    assert 300 <= r.clock.monotonic() < 303 and got._account.outstanding() == {}


def test_a_piece_that_comes_after_the_deadline_there_was_renews_nothing(rig):
    """It is judged by the old deadline first."""
    waits = []

    class Late(Wire):
        def _take(self, n):
            if self.at and not waits:
                waits.append(1)
                self.clock.advance(300.5)
            return super()._take(n)

    r = rig(lambda request: ([], Late(table(request, 3000), piece=K, clock=r.clock)))
    r.start(max_workers=1, retries=1)
    got = r.ended()
    assert [(a.outcome, a.kind) for a in r.first(got).attempts] == [("retryable", "connection_error"), ("ok", None)]
    assert got.complete and got[0].n_rows == 3000


def test_the_engines_own_work_takes_nothing_of_the_time_and_is_no_part_of_the_record(rig, monkeypatch):
    r = rig(lambda request: ([], Wire(table(request, 3000), piece=8 * K, clock=r.clock, step=1.0 / (256 * K))))
    real = S.ProvisionalStore.flush
    monkeypatch.setattr(S.ProvisionalStore, "flush", lambda self: (r.clock.advance(100.0), real(self)))
    r.start(max_workers=1, retries=0, timeout=2.0, deadline=2.0)
    got = r.ended()
    (attempt,) = r.first(got).attempts
    assert got.complete and r.clock.monotonic() > 1000 and attempt.seconds < 2.0
    assert [e.seconds for e in r.events if isinstance(e, AttemptFinished)] == [attempt.seconds]


@pytest.mark.parametrize("when", ["while it works", "as it reads again"])
def test_the_timer_of_the_old_deadline_ends_nothing(rig, monkeypatch, when):
    """It fires while the time stands still, or when it has just moved: the
    attempt goes on, and is ended by the new deadline alone."""
    reads, reading, on = [], threading.Event(), threading.Event()

    class Held(Wire):
        def _take(self, n):
            reads.append(1)
            if len(reads) == 4:
                reading.set()
                assert on.wait(WAIT)
            return super()._take(n)

    r = rig(lambda request: ([], Held(table(request, 6000), piece=32 * K, clock=r.clock)))
    held, go = held_flush(monkeypatch)
    looked = []
    again = inflight._Attempt.due_again
    monkeypatch.setattr(inflight._Attempt, "due_again", lambda self, was: looked.append(again(self, was)) or looked[-1])
    run = r.start(max_workers=1, retries=0, timeout=5.0, deadline=5.0)
    assert held.wait(WAIT)
    if when == "while it works":
        r.clock.advance(100.0)
        assert until(lambda: looked, WAIT) and looked == [None]  # it stands still: nothing is armed
        go.set()
        assert reading.wait(WAIT) and until(lambda: len(looked) > 1, WAIT) and looked[1] > 100.0
        assert not run.state.terminal
        r.clock.advance(4.0)
    else:
        r.clock.advance(3.0)
        go.set()
        assert reading.wait(WAIT)
        r.clock.advance(3.0)  # past the old deadline, not the new
        assert until(lambda: looked, WAIT) and 7.5 < looked[-1] <= 8.0
    on.set()
    assert r.ended().complete


# --------------------------------------------------------------------------
# What ends it while it works
# --------------------------------------------------------------------------


def test_a_cancel_does_not_wait_for_a_flush_that_is_stuck(rig, monkeypatch):
    """Only the expiry stands still. The run ends with the writer where it is;
    what that holds stays charged until it returns, and nothing is armed or
    committed after."""
    r = rig(lambda request: ([], Wire(table(request, 6000), piece=32 * K)))
    held, go = held_flush(monkeypatch)
    commits, commit = [], S.SegmentBuilder.commit
    monkeypatch.setattr(S.SegmentBuilder, "commit", lambda self, *a, **kw: commits.append(1) or commit(self, *a, **kw))
    run = r.start(max_workers=1)
    assert held.wait(WAIT)
    run.cancel()
    got = r.ended()  # the gate is still shut
    assert not go.is_set() and run.state == RunState.CANCELLED and got[0].n_rows == 0
    assert got._account.outstanding().get("retained_bytes", 0) > 0 and r.engine.sends_in_flight == 1
    assert r.engine._timers.entries() == ()
    go.set()
    assert until(lambda: got._account.outstanding() == {} and r.engine.sends_in_flight == 0, WAIT)
    assert not commits and r.engine._timers.entries() == ()


def test_a_close_names_a_writer_that_is_stuck(rig, monkeypatch):
    r = rig(lambda request: ([], Wire(table(request, 6000), piece=32 * K)))
    held, go = held_flush(monkeypatch)
    r.start(max_workers=1)
    assert held.wait(WAIT)
    assert any("send" in name for name in map(str, r.engine.close(0.2)))
    go.set()
    assert until(lambda: r.engine.close(WAIT) == (), WAIT)


@pytest.mark.parametrize("when", ["in the middle", "at the last flush"])
def test_a_flush_that_fails_is_this_works_own_error(rig, monkeypatch, when):
    """No trouble of the connection's: it is not sent again. The rows go once,
    and what was committed before stays."""
    r = rig(lambda request: ([], Wire(table(request, 3000), piece=8 * K)), states=2)
    real, let_go, discards = S.ProvisionalStore.flush, S.ProvisionalStore.discard, []

    def flush(self):
        last = self.n_rows == 3000 and not self.pending and self._spare == 0
        if r.transport.sends == 2 and (self.n_rows > 500 if when == "in the middle" else last):
            raise OSError("no space left on the device")
        real(self)

    def discard(self):
        if self.storage.left:
            discards.append(self.n_rows)
        let_go(self)

    monkeypatch.setattr(S.ProvisionalStore, "flush", flush)
    monkeypatch.setattr(S.ProvisionalStore, "discard", discard)
    r.start(max_workers=1, retries=3)
    got = r.ended()
    one, two = [w for w in got.coverage.work if w.work.kind == "data"]
    assert r.transport.sends == 2 and one.state == "answered" and got[0].n_rows == 3000
    assert two.state == "failed" and two.failure.kind == "exception" and [a.outcome for a in two.attempts] == ["fatal"]
    assert "OSError" in two.failure.reason and len(discards) == 1 and got._account.outstanding() == {}


@pytest.mark.parametrize("flushed", [False, True], ids=["after rows were staged", "after a segment was flushed"])
def test_a_connection_that_breaks_in_the_middle_ends_as_it_always_did(rig, monkeypatch, flushed):
    monkeypatch.setattr(S, "SEGMENT_ROWS", 1000)
    sealed, stops = [], []
    real = S.ProvisionalStore.flush
    monkeypatch.setattr(S.ProvisionalStore, "flush", lambda self: sealed.append(sum(s.sealed for s in self.staged.segments or ())) or real(self))

    def body(request):
        data = table(request, 6000)
        cut = not stops
        stops.append(1)
        whole = Wire(data if not cut else data[:120 * K if flushed else 80 * K], piece=16 * K)
        return [("Content-Length", str(len(data)))], whole

    r = rig(body)
    r.start(max_workers=1, retries=1)
    got = r.ended()
    one, two = r.first(got).attempts
    assert (one.outcome, one.kind, one.status, one.bytes) == ("retryable", "connection_error", None, 120 * K if flushed else 80 * K)
    assert two.outcome == "ok" and got.complete and got[0].n_rows == 6000 and got._account.outstanding() == {}
    assert (max(sealed) > 0) or not flushed


@pytest.mark.parametrize("size", [M, M + 1])
def test_a_listing_answered_by_a_very_long_error_object_is_asked_for_again(rig, size):
    """The one change that data replies have in common, however they are read: a
    JSON object longer than a MiB is not read."""
    from cendat.testing import tract_case

    r = rig(lambda request: ([], Wire(b'{"error": "' + b"x" * (size - 13) + b'"}')))
    r.case = tract_case()
    r.engine.close()
    r.engine = ReferenceEngine(Scenario(r.case), Credential(TEST_KEY), clock=r.clock, transport=r.transport)
    r.start(retries=2)
    got = r.ended()
    (lookup,) = [w for w in got.coverage.work if w.work.kind == "lookup"]
    kind, sends = ("error_object", 1) if size == M else ("malformed_reply", 3)
    assert lookup.state == "failed" and [a.kind for a in lookup.attempts] == [kind] * sends and r.transport.sends == sends


# --------------------------------------------------------------------------
# What is flushed, and when
# --------------------------------------------------------------------------


@pytest.mark.parametrize("rows", [1, 300, 12_000])
def test_every_batch_is_followed_by_a_flush_outside_the_turn_before_the_verdict(rig, monkeypatch, rows):
    """However much of the reply only its end lets be read."""
    r = rig(lambda request: ([], Wire(table(request, rows))))
    seen = []
    add, flush, verdict = S.ProvisionalStore.add, S.ProvisionalStore.flush, A.R.Receiver.finish

    def adding(self, batch):
        seen.append("add")
        return add(self, batch)

    def flushing(self):
        assert not permit.held()
        seen.append("flush")
        return flush(self)

    def finishing(self, **kw):
        seen.append("verdict")
        return verdict(self, **kw)

    monkeypatch.setattr(S.ProvisionalStore, "add", adding)
    monkeypatch.setattr(S.ProvisionalStore, "flush", flushing)
    monkeypatch.setattr(A.R.Receiver, "finish", finishing)
    r.start(max_workers=1)
    assert r.ended()[0].n_rows == rows
    if rows == 1:
        assert seen == ["add", "verdict"]  # all of it in one turn: nothing is pending that a flush could write
        return
    assert seen[-1] == "verdict" and seen[-2] == "flush" and seen.count("add") == -(-rows // 256)
    assert all(after == "flush" for one, after in zip(seen, seen[1:]) if one == "add")


@pytest.mark.parametrize("when", ["after the first batch", "after a flush"])
def test_a_key_supplied_while_the_reply_arrives_is_looked_for_in_every_row_that_is_left(rig, monkeypatch, when):
    other = "f00d" * 10
    r = rig(lambda request: ([], Wire(table(request, 3000).replace(b'"7"', b'"' + other.encode() + b'"', 1), piece=8 * K)))
    owner, name = (S.ProvisionalStore, "add") if when == "after the first batch" else (S.ProvisionalStore, "flush")
    real, done = getattr(owner, name), []

    def then(self, *a):
        out = real(self, *a)
        if self.n_rows and not done:
            done.append(1)
            threading.Thread(target=lambda: r.engine.set_credential(Credential(other))).start()
            time.sleep(0)
        if done:
            assert until(lambda: r.engine._credential_now() is not None and r.engine._credential_now().length == 40, WAIT)
        return out

    monkeypatch.setattr(owner, name, then)
    r.start(max_workers=1, retries=0)
    got = r.ended()
    assert r.first(got).failure.kind == "credential_echo" and got[0].n_rows == 0 and got._account.outstanding() == {}


# --------------------------------------------------------------------------
# The work between two reads
# --------------------------------------------------------------------------


def watch_reads(monkeypatch):
    """Of each read of the wire, the units, the bytes of text and the seconds
    since the one before."""
    seen, take, reading, finish = [], A.Arrival.take, A.Arrival.reading, A.Arrival.finish
    state = {"text": 0, "at": None}

    def taking(self, piece):
        state["text"] += len(piece)
        return take(self, piece)

    def close(self):
        now = time.perf_counter()
        if state["at"] is not None and self.streams:
            seen.append((self._since, state["text"], now - state["at"]))
        state["at"], state["text"] = now, 0

    def again(self):
        close(self)
        return reading(self)

    def ending(self, seconds):
        out = finish(self, seconds)
        if self.streams and state["at"] is not None:
            seen.append((self._since, 0, time.perf_counter() - state["at"]))
        state["at"] = None
        return out

    monkeypatch.setattr(A.Arrival, "take", taking)
    monkeypatch.setattr(A.Arrival, "reading", again)
    monkeypatch.setattr(A.Arrival, "finish", ending)
    return seen


def test_what_one_read_brings_is_bounded_whatever_the_reply_compressed_to_so_far(rig, monkeypatch):
    """Rows that hardly compress, then rows that repeat: one read of the usual
    size would bring megabytes, and all their work. The seconds are printed,
    and only a grossly longer wait fails."""
    rng = random.Random(10)
    letters = string.ascii_letters + string.digits

    def body(request):
        header = header_of(request)
        state = request.in_[0][1][0]

        def row(n, cell):
            return json.dumps([state if h == "state" else f"{n:06d}" if h == "county" else cell for h in header], separators=(",", ":"))

        lines = [row(n, "".join(rng.choices(letters, k=95))) for n in range(4000)] + [row(n, "0" * 95) for n in range(4000, 40_000)]
        data = ("[" + json.dumps(header) + "," + ",".join(lines) + "]").encode()
        sizes.append(len(data))
        return GZIP, Wire(gzip.compress(data, 6), piece=64 * K)

    sizes = []
    seen = watch_reads(monkeypatch)
    slow = S.ProvisionalStore.flush
    sealed = [0]

    def flush(self):  # a disk that takes its time for each segment
        n = sum(s.sealed for s in self.staged.segments or ())
        if n > sealed[0]:
            sealed[0] = n
            time.sleep(0.05)
        slow(self)

    monkeypatch.setattr(S.ProvisionalStore, "flush", flush)
    r = rig(body)
    r.start(max_workers=1)
    assert r.ended()[0].n_rows == 40_000
    text, units, gap = max(s[1] for s in seen), max(s[0] for s in seen[:-1]), max(s[2] for s in seen)
    print(f"{sizes[0]:,} bytes of text in {len(seen):,} reads: at most {text:,} bytes and {units} units between two, {gap * 1000:.0f} ms; "
          f"at the end {seen[-1][0]} units, {sealed[0]} segments")
    assert text <= http_module.PACKED_READ * 1032 + 64 * K
    # A batch is 256 rows, or 64 KiB of them; then the seal's columns.
    assert units <= text // (256 * 60) + 8
    assert seen[-1][0] <= (A.BACKLOG + 64 * K) // (256 * 60) + 40
    assert gap < 20.0


@pytest.mark.parametrize("packed", [False, True], ids=["plain", "gzip"])
@pytest.mark.parametrize("size", [64 * K + 1, 500_000, M])
def test_a_very_long_row_in_the_middle_does_not_stop_the_reading(rig, monkeypatch, size, packed):
    """It takes more than the text that may wait at once, and more comes after it."""
    bodies = []

    def body(request):
        if not bodies:
            rows = json.loads(table(request, 12_000))
            at = [k for k, h in enumerate(rows[0]) if h not in ("state", "county", "GEO_ID")][0]
            rows[6000][at] = ""
            rows[6000][at] = "a" * (size - len(json.dumps(rows[6000], separators=(",", ":"))))
            assert len(json.dumps(rows[6000], separators=(",", ":"))) == size
            bodies.append(json.dumps(rows, separators=(",", ":")).encode())
        return (GZIP, Wire(gzip.compress(bodies[0], 6))) if packed else ([], Wire(bodies[0]))

    seen = watch_reads(monkeypatch)
    r = rig(body)
    r.start(max_workers=1, retries=0)
    got = r.ended()
    assert got.complete and got[0].n_rows == 12_000 and len(seen) >= len(bodies[0]) // (64 * K)
    assert r.first(got).attempts[0].bytes == len(bodies[0])


@pytest.mark.parametrize("layers, most", [(0, 64 * K), (1, 4096), (2, 4)])
def test_the_size_of_a_read_follows_the_compression_there_can_be(rig, layers, most):
    asked = []

    class Asked(Wire):
        def read1(self, n=-1):
            asked.append(n)
            return super().read1(n)

    def body(request):
        data = table(request, 40)
        for _ in range(layers):
            data = zlib.compress(data) if layers == 2 and _ == 0 else gzip.compress(data)
        encoding = [[], GZIP, [("Content-Encoding", "deflate, gzip")]][layers]
        return encoding, Asked(data)

    r = rig(body)
    r.start(max_workers=1)
    assert r.ended()[0].n_rows == 40 and set(asked) == {most}


@pytest.mark.parametrize("each, read", [(8 * K, True), (16, False)])
def test_a_long_reply_may_be_made_of_many_compressed_members_but_not_of_empty_ones(rig, monkeypatch, each, read):
    """A server that writes one for each block it compresses: as many as the
    text pays for. (The limit is lowered: the reply need not be as long.)"""
    monkeypatch.setattr(http_module, "MAX_GZIP_MEMBERS", 128)

    def body(request):
        data = table(request, 60_000 if read else 1000)[: 200 * each]
        rows = data[: data.rindex(b"],") + 1] + b"]"
        members = [gzip.compress(rows[a:a + each], 1) for a in range(0, len(rows), each)]
        assert len(members) > 190
        return GZIP, Wire(b"".join(members))

    r = rig(body)
    r.start(max_workers=1, retries=0)
    got = r.ended()
    assert got.complete is read and (read or r.first(got).failure.kind == "connection_error")


def test_a_wide_segment_is_sealed_beside_the_reads_and_not_in_one_go(rig, monkeypatch):
    """Each read is followed by a few of its columns: none waits for all."""
    monkeypatch.setattr(S, "SEGMENT_ROWS", 4096)
    seen = watch_reads(monkeypatch)
    steps, real = [], S.ProvisionalStore.seal_step
    monkeypatch.setattr(S.ProvisionalStore, "seal_step", lambda self, *a: steps.append(len(seen)) or real(self, *a))
    r = rig(lambda request: ([], Wire(table(request, 40_000), piece=16 * K)))
    r.start(max_workers=1, budgets=Budgets())
    assert r.ended()[0].n_rows == 40_000
    assert steps and max(steps.count(k) for k in set(steps[:-10])) <= 4  # but at the end of the reply


# --------------------------------------------------------------------------
# Limits that were given
# --------------------------------------------------------------------------


CUTS = [(64 * K, False), (48 * K, False), (32 * K, False), (8 * K, False), (1000, False), (64 * K, True), (700, True)]


def verdicts(rig, body, **budgets):
    """What the first work comes to, for the same body in pieces of many sizes."""
    out = {}
    for piece, packed in CUTS:
        def answer(request, piece=piece, packed=packed):
            data = body(request)
            return (GZIP, Wire(gzip.compress(data), piece=piece)) if packed else ([], Wire(data, piece=piece))

        r = rig(answer)
        r.start(retries=0, budgets=Budgets(**budgets))
        got = r.ended()
        work = r.first(got)
        out[piece, packed] = (work.state, work.failure and (work.failure.kind, work.failure.limit), got[0].n_rows,
                              work.attempts[0].bytes)
        assert got._account.outstanding() == {}
    return out


def long_row(request, size, before=5, after=5):
    """A table with one row of exactly ``size`` bytes among others."""
    rows = json.loads(table(request, before + 1 + after))
    at = [k for k, h in enumerate(rows[0]) if h not in ("state", "county", "GEO_ID")][0]
    rows[before + 1][at] = ""
    rows[before + 1][at] = "a" * (size - len(json.dumps(rows[before + 1], separators=(",", ":"))))
    return json.dumps(rows, separators=(",", ":")).encode()


@pytest.mark.parametrize("spaces", [70_000, 95_000, 150_000, 400_000])
@pytest.mark.parametrize("where", ["after the table", "between two rows", "before the header"])
def test_bytes_that_came_together_are_not_held_against_a_given_limit(rig, spaces, where):
    """White space is no row: however much came at once, nothing of it is kept."""

    def body(request):
        rows = table(request, 2)
        at = {"after the table": len(rows), "between two rows": rows.rindex(b",["), "before the header": 1}[where]
        return rows[:at] + b" " * spaces + rows[at:]

    seen = verdicts(rig, body, bytes_in_flight=100_000)
    assert {v[:3] for v in seen.values()} == {("answered", None, 2)}, seen


@pytest.mark.parametrize("limit, rows", [(5_000, 40), (100_000, 700), (300_000, 2_000)])
def test_ordinary_rows_are_read_under_a_given_limit_however_they_came(rig, limit, rows):
    """Together they are longer than the limit; none is."""

    def body(request):
        lines = json.loads(table(request, rows))
        at = [k for k, h in enumerate(lines[0]) if h not in ("state", "county", "GEO_ID")][0]
        for line in lines[1:]:
            line[at] = "a" * 300
        data = json.dumps(lines, separators=(",", ":")).encode()
        assert len(data) > 2 * limit
        return data

    seen = verdicts(rig, body, bytes_in_flight=limit)
    assert {v[:3] for v in seen.values()} == {("answered", None, rows)}, seen


@pytest.mark.parametrize("limit", [2_000, 30_000, 100_000, 300_000])
@pytest.mark.parametrize("over", [0, 1])
def test_a_row_longer_than_a_given_limit_is_refused_however_it_came(rig, limit, over):
    """What must be held whole is one row; the longest that may be is the limit."""
    seen = verdicts(rig, lambda request: long_row(request, limit + over), bytes_in_flight=limit)
    want = ("limit_exceeded", ("limit_exceeded", "bytes_in_flight"), 0) if over else ("answered", None, 11)
    assert {v[:3] for v in seen.values()} == {want}, seen


@pytest.mark.parametrize("limit", [2_000, 30_000, 100_000])
@pytest.mark.parametrize("what", ["ordinary rows", "a row at the limit", "white space", "an error page"])
def test_what_may_be_held_beside_a_small_given_limit_is_bounded(rig, monkeypatch, limit, what):
    """Of the bytes that are no rows yet: the piece just read, and what a batch is
    cut from, at most 128 KiB more than the limit. Of a body that is no table,
    its first MiB, by which it is told what it is."""
    most, seen = [0], []
    take, start, work = A.Arrival.take, A.Arrival._start, A.Arrival._work

    def look(self):
        rows = self.receiver.rows.held if self.receiver is not None else 0
        most[0] = max(most[0], rows + len(self.body))
        seen.append(len(self.receiver._head) if self.receiver is not None else 0)

    def taking(self, piece):
        assert len(piece) <= A.PIECE
        try:
            return take(self, piece)
        finally:
            look(self)

    monkeypatch.setattr(A.Arrival, "take", taking)
    monkeypatch.setattr(A.Arrival, "_start", lambda self, n: look(self) or start(self, n))
    monkeypatch.setattr(A.Arrival, "_work", lambda self, final: look(self) or work(self, final))  # a piece more is here

    def body(request):
        return {"ordinary rows": lambda: table(request, 12_000), "a row at the limit": lambda: long_row(request, limit, 700, 700),
                "white space": lambda: table(request, 2) + b" " * 500_000,
                "an error page": lambda: b"<html>" + b"x" * (3 * M)}[what]()

    for piece, packed in CUTS:
        most[0] = 0

        def answer(request, piece=piece, packed=packed):
            data = body(request)
            return (GZIP, Wire(gzip.compress(data), piece=piece)) if packed else ([], Wire(data, piece=piece))

        r = rig(answer)
        r.start(retries=0, budgets=Budgets(bytes_in_flight=limit))
        assert r.run.wait(WAIT)
        assert most[0] <= limit + 128 * K, (piece, packed, most[0])
        assert max(seen) <= (M if what == "an error page" else 4 * K)


@pytest.mark.parametrize("bad", ["before it", "in it", "in its batch"])
@pytest.mark.parametrize("limit", [20_000, 100_000])
def test_what_is_wrong_with_a_table_and_what_is_too_long_in_it_come_in_the_replys_order(rig, bad, limit):
    def body(request):
        data = long_row(request, limit + 1, before=400 if bad == "before it" else 3)
        if bad == "before it":
            return data.replace(b"],[", b"],[1,", 1)
        at = data.index(b"aaaa") if bad == "in it" else data.rindex(b",[") + 3
        return data[:at] + b"\\q" + data[at + 2:]  # no escape: the row is not JSON

    seen = verdicts(rig, body, bytes_in_flight=limit)
    assert len({v[:3] for v in seen.values()}) == 1, seen


@pytest.mark.parametrize("behind", [False, True], ids=["first", "behind"])
@pytest.mark.parametrize("limit, read", [(70, False), (72, True), (200, True)])
def test_a_given_limit_on_one_reply_counts_it_unpacked_from_every_layer(rig, monkeypatch, behind, limit, read):
    """Packed twice it is longer after one layer than at the end: that is nobody's reply."""
    sizes = {}

    def body(request):
        data = table(request, 1)
        inner = gzip.compress(data, 0)
        sizes.update(whole=len(data), inner=len(inner))
        return [("Content-Encoding", "gzip, gzip")], Wire(gzip.compress(inner))

    r = rig(body)
    if behind:
        r.transport.http.send = as_a_body(r.transport.http.send)
    r.start(retries=0, budgets=Budgets(reply_bytes=limit))
    work = r.first(r.ended())
    assert sizes["whole"] == 72 < sizes["inner"]
    assert work.state == ("answered" if read else "limit_exceeded")
    assert read or work.failure.limit == "reply_bytes"


def as_a_body(send):
    """The transport, given nobody who takes a reply in as it arrives."""
    from .arrivals import OnlyWhole

    return lambda request, context: send(request, dataclasses.replace(context, decoding=OnlyWhole(context.decoding)))


@pytest.mark.parametrize("behind", [False, True], ids=["first", "behind"])
def test_what_an_inner_layer_makes_is_bounded_under_a_given_limit(rig, behind):
    """A small table, and after its member a long run that is no other one: it
    is passed over a step at a time, and not for ever."""
    r = rig(lambda request: ([("Content-Encoding", "gzip, deflate")],
                             Wire(zlib.compress(gzip.compress(table(request, 3)) + b"\0" * (4 * M), 9))))
    if behind:
        r.transport.http.send = as_a_body(r.transport.http.send)
    r.start(retries=0, budgets=Budgets(reply_bytes=64 * K))
    work = r.first(r.ended())
    assert work.state == "limit_exceeded" and work.failure.limit == "reply_bytes"


# --------------------------------------------------------------------------
# A key in a long reply, and one that is given late
# --------------------------------------------------------------------------


@pytest.mark.parametrize("behind", [False, True], ids=["as it arrives", "whole"])
def test_a_long_reply_that_repeats_the_key_fails_its_work_and_no_other(rig, behind):
    """With more batches after the key than there are frames."""
    n = 256 * (sys.getrecursionlimit() + 200)

    def body(request):
        if request.in_[0][1][0] != STATES[1]:
            return [], Wire(table(request, 2))
        rows = json.loads(table(request, 1))
        rows[1] = [TEST_KEY] * len(rows[0])
        short = json.dumps(["1"] * len(rows[0]), separators=(",", ":"))
        return [], Wire(json.dumps(rows, separators=(",", ":"))[:-1].encode() + ("," + short).encode() * n + b"]")

    r = rig(body, states=3)
    if behind:
        r.transport.http.send = as_a_body(r.transport.http.send)
    r.start(max_workers=1, retries=0)
    got = r.ended()
    states = [(w.state, w.failure and w.failure.kind) for w in got.coverage.work if w.work.kind == "data"]
    assert states == [("answered", None), ("failed", "credential_echo"), ("answered", None)]
    assert got[0].n_rows == 4 and got._account.outstanding() == {} and TEST_KEY not in repr(got.failures) + repr(r.events)


@pytest.mark.parametrize("when", ["after its batch", "after a flush", "after a seal"])
def test_a_key_given_late_is_looked_for_in_rows_that_were_staged_long_ago(rig, monkeypatch, when):
    """Its text stands far beyond the first bytes, which are kept for another
    reason: only the rows themselves can show it."""
    other, at = "f00d" * 10, 2500
    monkeypatch.setattr(S, "SEGMENT_ROWS", 2048)

    def body(request):
        data = table(request, 9000).replace(b'"%d"' % at, b'"' + other.encode() + b'"', 1)
        assert data.index(other.encode()) > 16 * K
        return [], Wire(data, piece=8 * K)

    r = rig(body)
    owner, name = {"after its batch": (S.ProvisionalStore, "add"), "after a flush": (S.ProvisionalStore, "flush"),
                   "after a seal": (S.ProvisionalStore, "seal_step")}[when]
    real, done = getattr(owner, name), []

    def then(self, *a):
        out = real(self, *a)
        sealed = [s for s in self.staged.segments or () if s.sealed]
        if not done and self.n_rows > at + 300 and (when != "after a seal" or len(sealed) > 1):
            done.append(self.n_rows)
            r.engine.set_credential(Credential(other))
        return out

    monkeypatch.setattr(owner, name, then)
    r.start(max_workers=1, retries=0)
    got = r.ended()
    assert done and r.first(got).failure.kind == "credential_echo" and got[0].n_rows == 0 and got._account.outstanding() == {}


@pytest.mark.parametrize("what", ["many columns to seal", "a flush that takes its time"])
def test_the_bytes_that_wait_to_be_rows_stay_within_the_backlog(rig, monkeypatch, what):
    """While segments of many columns are sealed beside the reads, some do wait."""
    most, turns = [0], []
    reading, flush = A.Arrival.reading, S.ProvisionalStore.flush

    def again(self):
        if self.receiver is not None:
            most[0] = max(most[0], self.receiver.held)
        return reading(self)

    monkeypatch.setattr(A.Arrival, "reading", again)
    monkeypatch.setattr(S, "SEGMENT_ROWS", 512)
    if what == "a flush that takes its time":  # others get their turn, and this thread does nothing else
        monkeypatch.setattr(S.ProvisionalStore, "flush", lambda self: turns.append(1) or time.sleep(0) or flush(self))
    wide = 160
    header = ["state", "county", *(f"B{k:05d}_001E" for k in range(wide))]
    rows = [header] + [["01", f"{n:06d}", *(str(n * k % 9973) for k in range(wide))] for n in range(6000)]
    data = json.dumps(rows, separators=(",", ":")).encode()
    sink = Staging(wide + 2)
    lent = SimpleNamespace(permit=permit.Permit(), cancel=None, attempt=Still(), grant=None)
    call = SimpleNamespace(check=sink, streams=True, limit=None, page=64 * M, decoding=lent, room=2 * M,
                           context=SimpleNamespace(credentials=(), max_reply_bytes=64 * M))
    a = A.Arrival(call, lent, 200, (), {})
    for at in range(0, len(data), A.PIECE):
        a.reading()
        assert a.take(data[at:at + A.PIECE]) is None
    a.reading()
    reply = a.finish(0.0)
    assert a.error is None and reply.outcome == "table" and sink.n_rows == 6000 and len(data) > 4 * M
    assert A.PIECE < most[0] <= A.BACKLOG, most[0]
    a.abandon()


class Still:
    """An attempt whose time does not pass."""

    stretch = None

    def came(self, nbytes, *, hold):
        return None

    def go_on(self):
        pass


class Staging:
    """What an arrival's batches go to: a store of its own."""

    def __init__(self, width):
        self.width, self.n_rows, self.account = width, 0, Account({})

    def open(self, header, received=0):
        self.store = S.ProvisionalStore(self.width, range(self.width), self.account)
        return self

    def take(self, rows):
        self.n_rows += len(rows)
        return self.put(rows)

    def put(self, rows):
        return self.store.add(rows) if self.store is not None else None

    def refuse(self, refused):
        self.close()

    def ask_for_room(self, cancel):
        pass

    def arrived(self, reply, intake, over):
        return list(reply.table.header), self, reply

    def close(self):
        store, self.store = self.store, None
        if store is not None:
            store.discard()


# --------------------------------------------------------------------------
# A reply that is no table and does not end
# --------------------------------------------------------------------------


class Endless:
    """A body that comes a piece at a time, for ever; and an end to a test that
    would wait for ever. ``then(n)`` is called before the ``n``-th piece."""

    def __init__(self, first, piece, most, then=lambda n: None):
        self.first, self.piece, self.most, self.then, self.n = first, piece, most, then, 0

    def read1(self, n=-1):
        self.n += 1
        if self.n > self.most:
            raise AssertionError(f"still read after {self.most} pieces")
        self.then(self.n)
        return self.first if self.n == 1 else self.piece[:n]

    read = read1

    def close(self):
        pass


NO_TABLES = {
    "a page": (200, b"<html><body>", b"x"), "a page on HTTP 500": (500, b"<html><body>", b"x"), "an object": (200, b'{"a": "', b"y"),
    "a bad first row": (200, b'[["a"],[1],', b'["1"],'), "a table on HTTP 500": (500, b'[["a"],', b'["1"],'),
    "white space after a table": (200, b'[["state","county"],["01","001"]]', b" "), "white space": (200, b"  ", b" "), "a header and white space": (200, b'[["state","county"],', b" ")}


def endless(rig, monkeypatch, what, most, then=lambda n, clock: None, behind=False, **settings):
    status, first, unit = NO_TABLES[what]
    piece = unit * (64 * K // len(unit))
    wires = []

    def body(request):
        wires.append(Endless(first + unit * 3000, piece, most, lambda n: then(n, r.clock)))
        return [], wires[-1]

    r = rig(body)
    r.transport.adapter_send = lambda request, **kw: Serving(status, r.transport._local.answer[0], lambda: r.transport._local.answer[1]).send(
        request, **kw)
    if behind:
        r.transport.http.send = as_a_body(r.transport.http.send)
    r.start(retries=0, **settings)
    got = r.ended()
    assert got._account.outstanding() == {}
    return r.first(got), wires[0].n, r


@pytest.mark.parametrize("what", list(NO_TABLES))
def test_a_body_that_is_no_table_does_not_renew_the_default_deadline(rig, monkeypatch, what):
    """It comes, a piece every five seconds, and never ends: the deadline there
    was when it was known to be none is its last."""
    work, pieces, r = endless(rig, monkeypatch, what, 400, lambda n, clock: clock.advance(5.0) if n > 1 else None)
    assert work.state == "failed" and work.failure.kind == "connection_error" and [a.outcome for a in work.attempts] == ["retryable"]
    known = 1 if "page" in what or what in ("an object", "a table on HTTP 500") else M // (64 * K)  # until then it may yet be a table
    assert 60 <= pieces <= 60 + known + 4, pieces


def test_what_began_as_a_table_and_never_ends_is_told_as_no_table(rig, monkeypatch):
    """As much is read of it; but more than its length is known."""
    work, pieces, r = endless(rig, monkeypatch, "a bad first row", 2000)
    assert work.state == "failed" and [a.kind for a in work.attempts] == ["malformed_reply"]
    assert 64 * M < work.attempts[0].bytes < 65 * M


@pytest.mark.parametrize("what", [w for w in NO_TABLES if "white space" not in w and w != "a bad first row"])
def test_a_body_that_is_no_table_is_read_no_further_than_one_read_whole(rig, monkeypatch, what):
    """However fast it comes: the same end, and the same count, as for the same
    body read whole."""
    seen = []
    for behind in (False, True):
        work, pieces, r = endless(rig, monkeypatch, what, 2000, behind=behind)
        (attempt,) = work.attempts
        seen.append((work.state, work.failure.kind, work.failure.limit, attempt.outcome, attempt.kind, attempt.bytes))
        assert pieces <= 64 * M // (64 * K) + 3
    first, whole = seen
    assert first == whole and first[:5] == ("limit_exceeded", "limit_exceeded", "reply_bytes", "fatal", "reply_too_large")
    assert 64 * M < first[5] <= 64 * M + 64 * K


def test_a_table_that_keeps_coming_renews_it_and_has_no_such_end(rig, monkeypatch):
    """As long, and as slow."""
    monkeypatch.setattr(A.R, "SMALL_BODY", 128 * K)  # the white space that may come first

    def body(request):
        data = table(request, 12_000)
        wire = Wire(data, piece=4 * K)
        read = wire.read1
        wire.read1 = lambda n=-1: r.clock.advance(20.0) or read(n)
        return [], wire

    r = rig(body)
    r.start(retries=0, budgets=Budgets())
    got = r.ended()
    assert got.complete and got[0].n_rows == 12_000 and r.clock.monotonic() > 1000


PAGE = 300 * K


@pytest.fixture
def page(monkeypatch):
    """How much is read of a reply once nothing can come of it, small enough for
    a test to pass."""
    real = A._Call.__init__
    monkeypatch.setattr(A._Call, "__init__", lambda self, *a, **kw: real(self, *a, **{**kw, "page": PAGE} if "page" in kw else kw))


def spoilt(request, what, rows=110_000):
    """A long table with one row that is none, or one that repeats the key, at
    its middle; and where that stands."""
    data = table(request, rows)
    at = data.index(b"[", len(data) // 2)
    if what == "a bad row":
        return data[:at] + b"[1]," + data[at:], at
    header = json.loads(data[:data.index(b"]") + 1][1:])
    return data[:at] + json.dumps([TEST_KEY] * len(header)).encode() + b"," + data[at:], at


@pytest.mark.parametrize("ends", [True, False], ids=["and it ends", "and it does not"])
@pytest.mark.parametrize("what", ["a bad row", "the key"])
def test_a_table_spoilt_far_into_it_is_read_a_while_longer_and_told_as_what_it_is(rig, page, what, ends):
    """More had come before that row than is read of one that is none from its
    beginning. It is never called too long: nobody limited it, and more than
    that is known. A key that is there is no reason to ask again."""
    at = []

    def body(request):
        data, where = spoilt(request, what)
        at.append(where)
        assert where > PAGE and len(data) - where > M + 300 * K
        return [], Wire(data[:where + PAGE // 2] + b"]" if ends else data)

    r = rig(body, states=2)
    r.start(retries=2, max_workers=1)
    if what == "a bad row":
        for wait in (1.0, 2.0):
            assert until(lambda: any(isinstance(e, RetryScheduled) and e.attempt == len(at) for e in list(r.events)), WAIT)
            r.clock.advance(wait)
    got = r.ended()
    work = r.first(got)
    kind, attempts = ("malformed_reply", 3) if what == "a bad row" else ("credential_echo", 1)
    assert work.state == "failed" and work.failure.kind == kind and [a.kind for a in work.attempts] == [kind] * attempts
    for a in work.attempts:
        # (A row that is none is told from one that is not whole yet by the MiB after it.)
        assert a.bytes - at[0] <= max(PAGE, M if what == "a bad row" else 0) + 256 * K and (ends or a.bytes - at[0] > PAGE - 128 * K)
    assert got[0].n_rows == 0 and got._account.outstanding() == {} and TEST_KEY not in repr(got.failures) + repr(r.events)


@pytest.mark.parametrize("how", ["the connection breaks", "the deadline passes"])
def test_what_ends_the_wire_first_is_told_first(rig, page, how):
    """The key was there, and the reply never came to its end."""

    def body(request):
        data, at = spoilt(request, "the key")
        wire = Wire(data, piece=16 * K)
        read, seen = wire.read1, [0]

        def read1(n=-1):
            out = read(n)
            seen[0] += len(out)
            if seen[0] > at + 100 * K:
                if how == "the connection breaks":
                    raise ConnectionResetError("reset")
                r.clock.advance(400.0)
            return out

        wire.read1 = read1
        return [], wire

    r = rig(body)
    r.start(retries=0)
    work = r.first(r.ended())
    assert work.state == "failed" and work.failure.kind == "connection_error" and TEST_KEY not in repr(r.events)


def test_an_endless_table_with_the_key_ends(rig, monkeypatch):
    """At its true size: as much more as is read of a reply whole."""
    wires = []

    def body(request):
        header = json.dumps(header_of(request), separators=(",", ":")).encode()
        n = len(header_of(request))
        cells = lambda c: json.dumps([c] * n, separators=(",", ":")).encode()  # noqa: E731
        some = (cells("1") + b",") * (64 * K // (len(cells("1")) + 1))
        wires.append(Endless(b"[" + header + b"," + cells(TEST_KEY) + b",", some, 1100))
        return [], wires[-1]

    r = rig(body)
    r.start(retries=3)
    got = r.ended()
    work = r.first(got)
    (attempt,) = work.attempts
    assert work.failure.kind == attempt.kind == "credential_echo" and len(wires) == 1 and got[0].n_rows == 0
    assert 64 * M < attempt.bytes < 65 * M


def test_a_listing_longer_than_the_engine_leaves_room_for_names_the_engine(rig):
    from cendat.testing import tract_case

    r = rig(lambda request: ([], Wire(b'{"error": "' + b"x" * (3 * M) + b'"}')))
    r.case = tract_case()
    r.engine.close()
    r.engine = ReferenceEngine(Scenario(r.case), Credential(TEST_KEY), clock=r.clock, transport=r.transport,
                               settings=EngineSettings(bytes_in_flight=2 * M))
    r.start(retries=0)
    with pytest.raises(PlanLimitError) as info:
        r.ended()
    (issue,) = info.value.issues
    assert issue.path == ("engine", "bytes_in_flight") and "EngineSettings.bytes_in_flight" in issue.message and "budgets." not in issue.message
