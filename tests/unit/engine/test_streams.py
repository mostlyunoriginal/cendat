"""A data reply that is read as it arrives: the first of a run's works. It has no
length it may not pass but one that was given; its rows are checked and staged
while it comes, and nothing of it is anybody's before the last of it was judged.

What goes out behind it is read whole, up to what is reserved for a reply; one that
passes that is cut, and asked for again once it is the first. Interleavings are
made with gates; every wait has its own limit."""

import dataclasses
import gc
import threading

import pytest

from cendat.contracts import (
    AttemptFinished,
    Budgets,
    EngineSettings,
    Options,
    PlanLimitError,
    PlanPolicy,
    ProductRecord,
    ProductRef,
    Query,
    QueryError,
    RunSettings,
    RunState,
    WorkFinished,
)
from cendat.engine import Credential, load_result
from cendat.engine import attempts as A
from cendat.engine import budget as B
from cendat.engine import clock as clock_module
from cendat.engine import execute as X
from cendat.engine import inflight, permit
from cendat.engine import store as S
from cendat.engine.clock import VirtualClock
from cendat.testing import (
    TEST_KEY,
    Case,
    Drop,
    Gate,
    ReferenceEngine,
    Retryable,
    Rows,
    Scenario,
    Stall,
    TooLong,
    county_case,
    large_case,
    wide_case,
)

from .arrivals import reads_whole
from .catalog_support import until
from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name
from .window_kit import STATES, WAIT, Bench, answer, counties, works

#: Its runs have the widths they ask for, whatever width the suite is run at.
OWN_WIDTH = True
pytestmark = pytest.mark.usefixtures("delayed_threads")
K, M = 2**10, 2**20
ONE, TWO, THREE, FOUR = STATES[:4]


@pytest.fixture(autouse=True, params=["at once", "as it arrives"])
def path(request, monkeypatch):
    """Every test here runs both ways: a short reply read at its end, in one turn,
    and with none so short that it would be."""
    if request.param == "as it arrives":
        monkeypatch.setattr(A, "SHORT", 0)
    return request.param


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    """Every periodic look an hour away: what goes on was woken."""
    monkeypatch.setattr(inflight, "_RECHECK", 3600.0)
    monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)
    monkeypatch.setattr(X, "NET", 3600.0)


@pytest.fixture
def ceiling(monkeypatch):
    """What is reserved for one reply when nobody gave it (64 MiB), small enough
    for a test to pass."""

    def lower(nbytes):
        real = B.allowance

        def lowered(budgets, limit):
            most = real(budgets, limit)
            return most if budgets.given("reply_bytes") else most._replace(ceiling=min(most.ceiling, nbytes))

        monkeypatch.setattr(B, "allowance", lowered)
        return nbytes

    return lower


@pytest.fixture
def bench():
    made = []

    def make(case, *others, piece=512, **kw):
        made.append(Bench(case, *others, **kw))
        made[-1].engine.transport.piece = piece
        return made[-1]

    yield make
    for b in made:
        b.close()


@pytest.fixture
def arrivals(monkeypatch):
    """Every reply taken in: ``(work, whether as it arrived)``."""
    seen, init = [], A.Arrival.__init__

    def noted(self, call, *a):
        init(self, call, *a)
        seen.append((call.context.trace.work, self.streams))

    monkeypatch.setattr(A.Arrival, "__init__", noted)
    return seen


def alone(case, products=(), **kw):
    """What the run comes to one request at a time."""
    with ReferenceEngine(Scenario(case, products=products), Credential(TEST_KEY), clock=VirtualClock()) as engine:
        with engine.start(case.query, settings=RunSettings(max_workers=1, **kw)).result(timeout=60) as got:
            return answer(got)


def nothing_left(b, got):
    assert got._account.outstanding() == {}
    assert until(lambda: b.engine.supervisor.grants.bytes.total == 0, WAIT)


#: What :func:`ceiling` lowers the reservation to, and a reply longer than that.
#: (No less: a batch is cut out of 64 KiB, and a piece more may be waiting.)
SHORT, LONG = 140 * K, 900


def longer(state, rows=LONG, n=4):
    """One leaf a state, of one county each; ``state``'s reply is long."""
    return county_case({s: [f"{k + 1:03d}" for k in range(rows if s == state else 1)] for s in STATES[:n]},
                       variables=[f"B{k:05d}_001E" for k in range(14)])


def record(got, wid):
    return next(w for w in got.coverage.work if w.work.id == wid)


# --------------------------------------------------------------------------
# Which way, and that both ways come to the same
# --------------------------------------------------------------------------


def test_the_first_work_is_read_as_it_arrives_and_what_goes_out_behind_it_whole(bench, arrivals):
    b = bench(counties(4))
    for s in STATES[1:4]:
        b.hold(s)
    run = b.start(settings=RunSettings(max_workers=3))
    b.quiet(3)
    b.release(THREE)  # it went out behind the second, and comes before it
    b.release(TWO)
    b.quiet(1)
    b.release(FOUR)
    got = b.ended(run)
    assert got.complete and dict(arrivals) == {"w000001": True, "w000002": True, "w000003": False, "w000004": False}
    nothing_left(b, got)


def test_with_one_request_at_a_time_every_reply_is_read_as_it_arrives(bench, arrivals):
    b = bench(wide_case(60, {s: ["001", "003"] for s in STATES[:2]}))
    assert b.ended(b.start(settings=RunSettings(max_workers=1))).complete
    assert [streams for _, streams in arrivals] == [True] * 4


@pytest.mark.parametrize("what", ["plain", "in parts", "a code missing", "a bad row", "a place twice", "a column missing", "no rows"])
def test_a_result_is_the_same_however_its_replies_were_read(what):
    def make():
        many = [f"{k:03d}" for k in range(1, 700, 2)]
        if what == "in parts":
            return wide_case(120, {"10": many, "44": ["001"]})
        if what == "a code missing":
            return county_case({"10": many}, codes={"10": [*many, "701"]})
        case = county_case({"10": many, "44": ["001", "003"]})
        header, u = tuple(c.name for c in case.columns[0]), case.universes[0]
        rows = [tuple(r[u.position(n)] for n in header) for r in u.select([("state", ("10",))])]
        wrong = {"a bad row": (header, [*rows, rows[0][:-1] + ("no code!",)]), "a place twice": (header, [*rows, rows[5]]),
                 "a column missing": (header[1:], [r[1:] for r in rows]), "no rows": (header, [])}
        if what in wrong:
            case.on("data", Rows(*wrong[what]))
        return case

    seen = []
    for whole in (False, True):
        case = make()
        with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock()) as engine:
            engine.transport.piece = 1000
            if whole:
                reads_whole(engine.transport)
            with engine.start(case.query, settings=RunSettings(max_workers=1, retries=1)).result(timeout=60) as got:
                seen.append((answer(got), got.retained_bytes))
                assert got._account.outstanding() == {}
    assert seen[0] == seen[1]


# --------------------------------------------------------------------------
# Any length
# --------------------------------------------------------------------------


@pytest.mark.parametrize("last", ["good", "bad"])
def test_a_reply_longer_than_all_that_may_be_in_flight_needs_one_send(last):
    """One table that cannot be split, larger than the whole download budget,
    with no resend allowed: every row. With its last row bad: none, and
    everything given back."""
    n = 40_000
    case = large_case(n, n_measures=6, counties=1)
    if last == "bad":
        header, u = tuple(c.name for c in case.columns[0]), case.universes[0]
        good = [tuple(r[u.position(h)] for h in header) for r in u.select([])]
        case.on("data", Rows(header, [*good[:-1], good[-1][:-1] + (None,)]))
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock()) as engine:
        run = engine.start(case.query, settings=RunSettings(retries=0, budgets=Budgets(bytes_in_flight=2 * M)))
        with run.result(timeout=120) as got:
            (work,) = [w for w in got.coverage.work if w.work.kind == "data"]
            (attempt,) = work.attempts
            assert attempt.bytes > 2 * M and sum(s.kind == "data" for s in engine.sent) == 1
            if last == "good":
                assert got.complete and got[0].n_rows == n == attempt.rows
            else:
                assert not got.complete and got[0].n_rows == 0 and work.failure.kind == "malformed_reply"
            assert got._account.outstanding() == {} and got._account.used("retained_bytes") == got.retained_bytes


@pytest.mark.parametrize("behind", [False, True], ids=["read as it arrives", "read whole"])
def test_a_limit_on_one_reply_that_was_given_binds_and_costs_no_repeat(bench, arrivals, behind):
    """The same words, wherever the request stood; it is not made again,
    though there would be resends."""
    b = bench(longer(THREE))
    b.hold(TWO)
    b.hold(THREE)
    run = b.start(settings=RunSettings(max_workers=2 if behind else 1, retries=2, budgets=Budgets(reply_bytes=1500)))
    b.quiet(2 if behind else 1)
    b.release(TWO)
    b.quiet(1)
    b.release(THREE)
    got = b.ended(run)
    one = record(got, "w000003")
    assert dict(arrivals)["w000003"] is not behind
    assert one.state == "limit_exceeded" and one.failure.limit == "reply_bytes"
    assert one.failure.reason == "The run's limit on bytes of one reply (budgets.reply_bytes) was reached."
    assert [(a.outcome, a.kind) for a in one.attempts] == [("fatal", "reply_too_large")]
    assert [n.message for n in got.notices] == ["The run's limit on bytes of one reply of 1,500 (budgets.reply_bytes) was reached; "
                                                "the work it stopped ended limit_exceeded."]
    nothing_left(b, got)


# --------------------------------------------------------------------------
# A body that is cut
# --------------------------------------------------------------------------


@pytest.mark.parametrize("promoted", [True, False], ids=["the first by then", "still behind"])
def test_a_body_one_byte_too_long_is_cut_and_asked_for_again_as_it_arrives(bench, ceiling, arrivals, promoted):
    """Sent behind another, then the first, and then too long: it is still a
    body. Its attempt is recorded with the bytes that came, and the resend that
    was counted before it went out is the one that is made."""
    ceiling(SHORT)
    b = bench(longer(THREE))
    b.hold(TWO)
    b.hold(THREE)
    run = b.start(settings=RunSettings(max_workers=2, retries=1))
    b.quiet(2)
    if promoted:
        b.release(TWO)
        b.quiet(1)  # the third is the first now
        b.release(THREE)
    else:
        b.release(THREE)
        b.quiet(1)  # cut, and it waits for its turn
        assert b.sent().count(THREE) == 1
        b.release(TWO)
    got = b.ended(run)
    cut, sent = record(got, "w000003").attempts
    assert got.complete and (cut.outcome, sent.outcome) == ("cancelled", "ok")
    assert (cut.status, cut.kind, cut.bytes) == (None, None, SHORT) and sent.bytes > SHORT and sent.rows == LONG
    assert [streams for wid, streams in arrivals if wid == "w000003"] == [False, True]
    assert [(e.attempt, e.outcome, e.bytes) for e in b.heard(AttemptFinished) if e.work_id == "w000003"] == [
        (1, "cancelled", SHORT), (2, "ok", sent.bytes)]
    assert answer(got)["rows"] == alone(longer(THREE))["rows"]
    assert got._account.used("planned_sends") == 5
    nothing_left(b, got)


def test_the_repeat_stays_counted_until_the_body_is_in_though_its_work_is_the_first(bench, monkeypatch):
    freed, free = [], A.Sending.free_repeat

    def noted(self):
        if self.repeat is not None:
            freed.append(self.ws.work.id)
        free(self)

    monkeypatch.setattr(A.Sending, "free_repeat", noted)
    b = bench(counties(4))
    b.hold(TWO)
    b.hold(THREE)
    run = b.start(settings=RunSettings(max_workers=2))
    b.quiet(2)
    b.release(TWO)
    b.quiet(1)  # the third is the first; the fourth came behind it, and is in
    assert "w000003" not in freed and "w000004" in freed
    b.release(THREE)
    got = b.ended(run)
    assert got.complete and freed.count("w000003") == 1
    nothing_left(b, got)


@pytest.mark.parametrize("given", [False, True], ids=["left alone", "given"])
def test_without_a_resend_of_its_own_a_request_goes_only_as_the_first(bench, given):
    """With a limit on one reply there is nothing to repeat: the width is
    what it was."""
    b = bench(counties(4))
    b.hold(TWO)
    budgets = Budgets(reply_bytes=64 * M) if given else Budgets()
    run = b.start(settings=RunSettings(max_workers=3, retries=0, budgets=budgets))
    b.quiet(1)
    assert len(b.sent()) == (4 if given else 2)
    b.release(TWO)
    assert b.ended(run).complete


def test_a_resend_of_a_work_behind_waits_when_it_would_be_its_last(bench):
    case = counties(4)
    b = bench(case)
    b.hold(TWO)
    b.hold(THREE, Retryable(retry_after=1.0))
    run = b.start(settings=RunSettings(max_workers=2, retries=1))
    b.quiet(2)
    b.release(THREE)
    b.quiet(1)
    b.clock.advance(1.0)
    b.quiet(1)
    assert b.sent().count(THREE) == 1  # due, and it has no resend to spare for a cut
    b.release(TWO)
    got = b.ended(run)
    assert got.complete and [a.outcome for a in record(got, "w000003").attempts] == ["retryable", "ok"]


@pytest.mark.parametrize("attempts, beside", [(4, 0), (5, 1), (6, 2)])
def test_a_repeat_is_reserved_only_when_every_first_send_and_the_firsts_resends_are_left(bench, attempts, beside):
    """Three requests and one resend each. With four attempts to make: three
    first sends, and the first's own resend: none to spare."""
    b = bench(counties(3))
    b.hold(ONE)
    run = b.start(settings=RunSettings(max_workers=1, retries=1, budgets=Budgets(attempts=attempts)))
    b.quiet(1)
    b.release(ONE)
    assert b.ended(run).complete
    seen = []
    account = B.Account({"attempts": attempts, "planned_sends": 6})
    for _ in range(1):
        assert account.reserve({"attempts": 1, "planned_sends": 1})  # the first's
    for _ in range(2):  # each one behind: its first send, and a repeat after all that is owed
        owed = (1 - len(seen)) + 1  # the other's first send, and the first's resend
        repeat = account.reserve_behind({"attempts": 1, "planned_sends": 1}, max(0, owed) + 1)
        if repeat is None:
            break
        assert account.reserve({"attempts": 1, "planned_sends": 1})
        seen.append(repeat)
    assert len(seen) == beside


@pytest.mark.parametrize("what", ["plain", "parts"])
def test_what_the_works_left_may_want_is_never_taken_for_less(bench, monkeypatch, what):
    """The quick bound, against the count that looks at every work."""
    seen, real = [], X._Execution._provided

    def provided(self, ws, hand=None):
        seen.append((self._most_owed(), self._sends_owed(ws)))
        return real(self, ws, hand)

    monkeypatch.setattr(X._Execution, "_provided", provided)
    case = side_by_side(plain([ONE, TWO, THREE, "04", "05"])) if what == "plain" else side_by_side(parts([ONE, TWO, THREE]))
    b = bench(case)
    where = {} if what == "plain" else {"chunk": 2}  # nothing goes out beside a leaf's first part
    b.hold(TWO, **where)
    run = b.start(settings=RunSettings(max_workers=3, retries=2))
    b.quiet(1)
    b.release(TWO, *where.items())
    assert b.ended(run).complete
    assert seen and all(most >= owed for most, owed in seen), seen


@pytest.mark.parametrize("why", ["cut", "a bad last row"])
def test_the_second_replys_rows_may_come_in_another_order(monkeypatch, ceiling, tmp_path, why):
    """The service does not promise one. The result, and both ways of
    reloading it, are those of one good reply: nothing of the first is left, not
    even what was flushed."""
    case = county_case({ONE: ["001"], TWO: ["001"], THREE: ["001", "003"]}, name="reordered")
    case.chunking = (False,)
    header, u = tuple(c.name for c in case.columns[0]), case.universes[0]
    a, c = (tuple(r[u.position(n)] for n in header) for r in u.select([("state", (THREE,))]))
    first = (a, a, c) * 1200
    wrong = list(a)
    wrong[header.index("state")] = None
    second = tuple(reversed(first))
    product = ProductRecord.make(ref=case.query.targets[0].product, title="Test", kind="microdata")
    flushed, flush = [], S.ProvisionalStore.flush
    monkeypatch.setattr(S.ProvisionalStore, "flush", lambda self: flushed.append(self.n_rows) or flush(self))
    clock = VirtualClock()
    b = Bench(case, engine=ReferenceEngine(Scenario(case, products=(product,)), Credential(TEST_KEY), clock=clock), clock=clock)
    try:
        if why == "cut":
            ceiling(SHORT)
            b.hold(TWO)
            b.hold(THREE, Rows(header, first))
        else:
            case.on("data", Rows(header, first + (tuple(wrong),)), where={"state": THREE})
        case.on("data", Rows(header, second), where={"state": THREE})
        run = b.start(settings=RunSettings(max_workers=2 if why == "cut" else 1, retries=1))
        if why == "cut":
            b.quiet(2)
            b.release(THREE)
            b.quiet(1)
            b.release(TWO)
        with b.ended(run) as got:
            assert [x.outcome for x in record(got, "w000003").attempts] == ["cancelled" if why == "cut" else "retryable", "ok"]
            assert got.complete and got[0].page(2, 2 + len(second)).rows == second
            assert got._account.outstanding() == {} and max(flushed) >= len(first)
            got.save(tmp_path / "a")
            for from_disk in (False, True):
                with load_result(tmp_path / "a", from_disk=from_disk) as again:
                    assert again[0].page(2, 2 + len(second)).rows == second
    finally:
        b.close()


def test_a_cut_request_ends_with_the_run_that_is_cancelled_or_whose_key_is_refused(bench, ceiling):
    ceiling(SHORT)
    b = bench(longer(THREE))
    b.hold(TWO)
    b.hold(THREE)
    run = b.start(settings=RunSettings(max_workers=2))
    b.quiet(2)
    b.release(THREE)
    b.quiet(1)
    run.cancel()
    got = b.ended(run)
    assert run.state == RunState.CANCELLED and works(got)["w000003"] == ("cancelled", ["cancelled"])
    nothing_left(b, got)


# --------------------------------------------------------------------------
# Room for its rows
# --------------------------------------------------------------------------


@pytest.mark.parametrize("third", ["arrived", "staging its first batch", "staged, not posted"])
def test_the_first_finds_room_while_a_reply_behind_it_is_blocked_on_the_wire(bench, ceiling, monkeypatch, third, path):
    """What arrived behind it gives its rows up, by the hand that has them, and
    keeps its body; the first ends, and so do the ones staged again, before the
    blocked one says anything."""
    if path == "at once":
        pytest.skip("so short a reply has the room here: see the next test")
    monkeypatch.setattr(X, "staged_bound", lambda nbytes, width: 0)  # else nothing goes behind it so near the limit
    many = {s: [f"{2 * k + 1:03d}" for k in range(400)] for s in STATES[:4]}
    many[ONE] = ["001"]
    make = lambda: county_case(many)  # noqa: E731
    rows = alone(make())["rows"]
    ceiling(SHORT)
    limit = 300 * K
    b = bench(make())
    for s in (TWO, THREE, FOUR):
        b.hold(s)
    held, go, told, gave = threading.Event(), threading.Event(), threading.Event(), []
    give = X._Intake.give_up_rows
    monkeypatch.setattr(X._Intake, "give_up_rows", lambda self: gave.append(threading.current_thread().name) or give(self))
    if third != "arrived":
        owner, name = (X._Standing, "yields") if "staging" in third else (inflight.Mailbox, "post")
        real = getattr(owner, name)

        def waits(self, *a):
            if threading.current_thread().name.endswith("-w000003-1") and not held.is_set():
                held.set()
                with permit.aside():  # somebody else's turn meanwhile
                    assert go.wait(WAIT)
                try:
                    return real(self, *a)
                finally:
                    told.set()
            return real(self, *a)

        monkeypatch.setattr(owner, name, waits)
    asked, call = threading.Event(), inflight.Mailbox.call_owner

    def calls(self, what):
        call(self, what)
        asked.set()
        if "staging" in third and held.is_set():  # it goes on only once the other was told so
            assert told.wait(WAIT)

    monkeypatch.setattr(inflight.Mailbox, "call_owner", calls)
    run = b.start(settings=RunSettings(max_workers=3, budgets=Budgets(retained_bytes=limit)))
    b.quiet(3)
    asked.clear()  # the first work's
    if third == "arrived":
        b.release(THREE)
        b.quiet(2)
    else:
        b.gates[THREE,].release()
        assert held.wait(WAIT)
    b.gates[TWO,].release()
    assert asked.wait(WAIT)
    go.set()
    b.quiet(1)  # the fourth is still on the wire
    ended = {e.work_id: e.state for e in b.heard(WorkFinished)}
    assert ended["w000002"] == ended["w000003"] == "answered", ended
    assert gave and all(("run" in name) == (third != "staging its first batch") for name in gave), gave
    b.release(FOUR)
    got = b.ended(run)
    assert got.complete and answer(got)["rows"] == rows
    nothing_left(b, got)


def test_no_look_at_every_work_is_taken_for_each_request_that_goes_out(bench, monkeypatch):
    """What the works left may want is counted one by one only when the quick
    bound does not settle it: with the run's counts at their defaults, never."""
    quick, slow = [], []
    most, owed = X._Execution._most_owed, X._Execution._sends_owed
    monkeypatch.setattr(X._Execution, "_most_owed", lambda self: quick.append(1) or most(self))
    monkeypatch.setattr(X._Execution, "_sends_owed", lambda self, ws: slow.append(1) or owed(self, ws))
    b = bench(counties(12))
    b.hold(TWO)
    run = b.start(settings=RunSettings(max_workers=4))
    b.quiet(1)
    b.release(TWO)
    assert b.ended(run).complete
    assert quick and not slow


def test_a_short_reply_takes_one_turn_and_one_call_into_the_store(bench, monkeypatch, path):
    """And what it leaves behind is let go at once: nothing of it waits for the
    cyclic collector."""
    turns, calls, ways = [], [], []
    take, finish = permit.Permit._take, A.Arrival.finish

    def taking(self, root, cancel):
        if threading.current_thread().name.startswith("cendat-send"):
            turns.append(1)
        return take(self, root, cancel)

    def finishing(self, seconds):
        reply = finish(self, seconds)
        ways.append(self.at_once)
        calls.append("finished")
        return reply

    monkeypatch.setattr(permit.Permit, "_take", taking)
    monkeypatch.setattr(A.Arrival, "finish", finishing)
    for name in ("secure", "add", "seal_step", "flush", "settled"):
        real = getattr(S.ProvisionalStore, name)
        monkeypatch.setattr(S.ProvisionalStore, name, lambda self, *a, _n=name, _r=real: calls.append(_n) or _r(self, *a))
    b = bench(counties(1, each=5))
    gc.collect()
    gc.disable()
    try:
        gc.set_debug(gc.DEBUG_SAVEALL)
        run = b.start(settings=RunSettings(max_workers=1))
        assert b.ended(run).complete
        gc.collect()
        left = {type(o).__name__ for o in gc.garbage}
    finally:
        gc.set_debug(0)
        gc.garbage.clear()
        gc.enable()
    assert not left & {"Arrival", "_Call", "_Attempt", "Decoding", "_Arriving", "TableCheck", "StagedRows", "Receiver", "_KeySearch",
                       "Grant"}, left
    before = calls[:calls.index("finished")]
    if path == "at once":
        assert ways == [True] and len(turns) == 1 and before == ["add"]
    else:
        assert ways == [False] and len(turns) > 1 and before == ["secure", "flush", "add", "flush", "settled", "flush"]


def test_a_reply_of_more_than_one_batch_goes_on_as_a_longer_one_does(bench, monkeypatch, path):
    ways, finish = [], A.Arrival.finish
    monkeypatch.setattr(A.Arrival, "finish", lambda self, s: (finish(self, s), ways.append((self.at_once, self.received)))[0])
    b = bench(counties(1, each=257))
    got = b.ended(b.start(settings=RunSettings(max_workers=1)))
    assert got.complete and got[0].n_rows == 257 and ways[0][0] is False and ways[0][1] < A.PIECE


@pytest.mark.parametrize("times, state, asks", [(1, "answered", 0), (2, "answered", 1), (9, "limit_exceeded", 1)])
def test_a_reply_whose_first_batch_finds_no_room_asks_outside_its_turn(bench, monkeypatch, arrivals, times, state, asks):
    """On either path: the same batch is offered again, then the run is asked and
    it is offered once more; its rows are counted once; refused again, that is
    final."""
    asked, offered, add, ask = [], [], S.ProvisionalStore.add, X._Standing.ask

    def adding(self, rows):
        offered.append(rows)
        return B.Refused("retained_bytes", 1, 0) if len(offered) <= times else add(self, rows)

    def asking(self, cancel):
        assert not permit.held()
        asked.append(1)
        return ask(self, cancel)

    monkeypatch.setattr(S.ProvisionalStore, "add", adding)
    monkeypatch.setattr(X._Standing, "ask", asking)
    b = bench(counties(1, each=5))
    got = b.ended(b.start(settings=RunSettings(max_workers=1)))
    one = record(got, "w000001")
    assert one.state == state and len(one.attempts) == 1 and len(asked) == asks and len(offered) == min(times + 1, 3)
    assert all(rows is offered[0] or rows == offered[0] for rows in offered)
    assert got[0].n_rows == (5 if state == "answered" else 0) and arrivals == [("w000001", True)]
    nothing_left(b, got)


def test_what_is_refused_when_nobody_else_holds_rows_is_final(bench):
    b = bench(longer(TWO, rows=400))
    got = b.ended(b.start(settings=RunSettings(max_workers=1, budgets=Budgets(retained_bytes=20 * K))))
    one = record(got, "w000002")
    assert one.state == "limit_exceeded" and one.failure.limit == "retained_bytes" and len(one.attempts) == 1
    assert record(got, "w000003").state == "answered"
    nothing_left(b, got)


def test_a_cancel_ends_a_wait_for_room(bench, monkeypatch):
    monkeypatch.setattr(X, "staged_bound", lambda nbytes, width: 0)
    b = bench(county_case({ONE: ["001"], TWO: [f"{k:03d}" for k in range(1, 900, 2)], THREE: ["001"]}))
    waiting = threading.Event()
    monkeypatch.setattr(X._Standing, "look", lambda self: None)  # nobody ever says there is room
    monkeypatch.setattr(X, "NET", 3600.0)  # and no look now and then: the cancel wakes it
    monkeypatch.setattr(X._Execution, "_make_way", lambda self: waiting.set())
    run = b.start(settings=RunSettings(max_workers=1, budgets=Budgets(retained_bytes=30 * K)))
    assert waiting.wait(WAIT)
    run.cancel()
    got = b.ended(run)
    assert run.state == RunState.CANCELLED
    assert until(lambda: got._account.outstanding() == {}, WAIT)


# --------------------------------------------------------------------------
# Leaves asked in several parts
# --------------------------------------------------------------------------


def side_by_side(*cases):
    """One query over the targets of several, each with a product of its own."""
    targets, columns, universes, layouts, levels = [], [], [], [], []
    for k, c in enumerate(cases):
        targets.append(dataclasses.replace(c.query.targets[0], product=ProductRef(dataset="acs/acs5", vintage=2023 - k)))
        columns += c.columns
        universes += c.universes
        layouts += c.layouts
        levels += c.levels
    query = Query(targets=tuple(targets), scope=cases[0].query.scope, options=Options(names=False, geoids=True))
    return Case(query, columns=columns, universes=universes, layouts=layouts, levels=levels, name="beside")


def plain(states):
    return county_case({s: ["001"] for s in states}, names=False)


def parts(states, n=60, counties=("001", "003")):
    return wide_case(n, {s: list(counties) for s in states})


def test_nothing_goes_behind_a_first_part_until_it_is_in(bench):
    """Two leaves of two parts at once, but the second's first part goes only
    when the first's is in."""
    b = bench(parts(STATES[:3]))
    b.hold(TWO, chunk=1)
    b.hold(TWO, chunk=2)
    run = b.start(settings=RunSettings(max_workers=4))
    b.quiet(1)
    assert b.sent() == [ONE, ONE, TWO]
    b.release(TWO, ("chunk", 1))
    b.quiet(1)
    assert THREE in b.sent()
    b.release(TWO, ("chunk", 2))
    got = b.ended(run)
    assert answer(got) == alone(parts(STATES[:3]))


@pytest.mark.parametrize("order", ["all in parts", "a plain leaf first"])
def test_the_scan_stops_at_a_first_part_while_it_is_behind_cut_or_tried_again(bench, ceiling, arrivals, order):
    """A finishes while the first part of B is out behind it, as a body; B is the
    first now, and C must not go out; then that part is cut, comes again without
    a limit, and only then is there anything to go by."""
    ceiling(SHORT)
    many = [f"{2 * k + 1:03d}" for k in range(450)]  # B's parts are long
    if order == "all in parts":
        # (The run's window opens with a leaf, so A is its second.)
        make = lambda: wide_case(60, {ONE: ["001"], TWO: ["001"], THREE: many, FOUR: ["001"]})  # noqa: E731
        b = bench(make())
        b.hold(TWO, chunk=2)
        b.hold(THREE, chunk=1)
        one, two, sent_two = (TWO, ("chunk", 2)), (THREE, ("chunk", 1)), lambda: b.sent().count(THREE)
        others = lambda: b.sent().count(FOUR)  # noqa: E731
    else:
        make = lambda: side_by_side(plain([ONE]), parts([ONE], counties=many), plain([ONE]))  # noqa: E731
        b = bench(make())
        for name, target, kw in (("A", 0, {}), ("B", 1, {"chunk": 1})):
            b.gates[name,] = gate = Gate(name)
            b.case.on("data", Stall(gate), target=target, **kw)
        one, two = ("A",), ("B",)
        sent_two = lambda: sum(s.target == 1 for s in b.engine.sent if s.path)  # noqa: E731
        others = lambda: sum(s.target == 2 for s in b.engine.sent if s.path)  # noqa: E731
    run = b.start(settings=RunSettings(max_workers=4))
    if order != "all in parts":
        b.quiet(1)  # A goes alone, for it proves the key
        assert others() == 0
        b.release(*one)
        b.quiet(1)
    else:
        b.quiet(2)
        b.release(*one)
        b.quiet(1)
    assert (sent_two(), others()) == (1, 0)  # B's first part is out, the first of all now, and nothing is behind it
    b.release(*two)
    got = b.ended(run)
    assert got.complete and answer(got)["rows"] == alone(make())["rows"]
    nothing_left(b, got)


@pytest.mark.parametrize("columns", [50, 7, 2])
@pytest.mark.parametrize("n", [3, 130])
def test_leaves_of_many_parts_join_whichever_way_each_was_read(n, columns):
    """However narrow the caller makes the parts. A small budget, so that the
    parts' rows count in both accounts."""
    from cendat.testing import ReversingScenarioTransport

    n = 5 if columns == 2 else n
    make = lambda: wide_case(n, {s: [f"{k:03d}" for k in range(1, 300, 2)] for s in STATES[:3]})  # noqa: E731
    settings = dict(plan=PlanPolicy(max_columns=columns), budgets=Budgets(bytes_in_flight=20 * M))
    want, case, clock = alone(make(), **settings), make(), VirtualClock()
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=clock, transport=ReversingScenarioTransport(clock=clock)) as engine:
        with engine.start(case.query, settings=RunSettings(max_workers=8, **settings)).result(timeout=60) as got:
            assert answer(got) == want and want["complete"] and got._account.outstanding() == {}


@pytest.mark.parametrize("first", ["as it arrives", "whole"])
@pytest.mark.parametrize("second", ["as it arrives", "whole"])
def test_a_join_takes_parts_of_both_kinds_in_the_first_parts_order(monkeypatch, first, second):
    counties_ = [f"{k:03d}" for k in range(1, 800, 2)]
    seen = []
    for ways in ((first, second), ("whole", "whole")):
        case = wide_case(60, {"10": counties_})
        go = A._go

        def going(ctx, sending, *a, ways=ways):
            box, head = ctx.mailbox, ctx.mailbox.head
            if sending.chunk is not None and ways[sending.chunk - 1] == "whole":
                box.head = None
            try:
                go(ctx, sending, *a)
            finally:
                box.head = head

        monkeypatch.setattr(A, "_go", going)
        u = case.universes[0]
        # The second part's rows come in another order.
        with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock()) as engine:
            plan = engine.plan(case.query)
            request = [w for w in plan.work if w.kind == "data"][1].request
            asked = [*request.get, "state", "county"]
            rows = [tuple(r[u.position(h)] for h in asked) for r in u.select([])]
            case.on("data", Rows(asked, rows[::-1]), chunk=2)
            with engine.start(plan, settings=RunSettings(max_workers=1)).result(timeout=60) as got:
                assert got.complete
                seen.append(answer(got)["rows"])
        monkeypatch.setattr(A, "_go", go)
    assert seen[0] == seen[1] and [r[-1] for r in seen[0][0]] == counties_


def test_four_large_parts_leave_room_for_the_next_send_and_the_join(monkeypatch, ceiling):
    """Together longer than all that may be in flight: what has no room beside
    the next part, a seal and the join is retained."""
    ceiling(700 * K)
    make = lambda: large_case(6000, n_measures=11, counties=1)  # noqa: E731
    settings = dict(plan=PlanPolicy(max_columns=4))
    want = alone(make(), **settings)
    monkeypatch.setattr(X, "LARGEST_SEAL", 200 * K)
    monkeypatch.setattr(X, "JOIN_WINDOW_BYTES", 500 * K)
    moved, add = [0, 0], S.ProvisionalStore.add

    def adding(self, rows):
        out = add(self, rows)
        if self.beside is not None:
            moved[0] = max(moved[0], self.in_flight)
            moved[1] = max(moved[1], self.nbytes - self.in_flight)
        return out

    monkeypatch.setattr(S.ProvisionalStore, "add", adding)
    case = make()
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock()) as engine:
        budgets = Budgets(bytes_in_flight=1700 * K)
        with engine.start(case.query, settings=RunSettings(budgets=budgets, **settings)).result(timeout=60) as got:
            assert answer(got) == want and want["complete"] and got._account.outstanding() == {}
            chunks = [w for w in got.coverage.work if w.work.kind == "data"]
            assert len(chunks) == 4 and sum(w.attempts[0].bytes for w in chunks) > 1700 * K
    assert moved[0] > 0 and moved[1] > 0


def test_a_part_that_was_read_as_it_arrived_is_kept_as_a_fragment(bench):
    case = parts([ONE], counties=("001", "003", "005"))
    case.on("data", Drop(("003",)), chunk=2)
    b = bench(case)
    got = b.ended(b.start(settings=RunSettings(max_workers=1)))
    assert sorted(f.n_rows for f in got[0].fragments) == [2, 3] and not got.complete
    want = alone_whole(case=lambda: parts([ONE], counties=("001", "003", "005")), script=lambda c: c.on("data", Drop(("003",)), chunk=2))
    assert [f._contents() for f in got[0].fragments] == want
    nothing_left(b, got)


def alone_whole(case, script):
    c = case()
    script(c)
    with ReferenceEngine(Scenario(c), Credential(TEST_KEY), clock=VirtualClock()) as engine:
        reads_whole(engine.transport)
        with engine.start(c.query, settings=RunSettings(max_workers=1)).result(timeout=60) as got:
            return [f._contents() for f in got[0].fragments]


def test_a_part_too_long_for_the_service_divides_its_leaf(bench):
    codes = {ONE: ["001", "003"]}
    case = county_case(codes, codes=codes, variables=[f"B{k:05d}_001E" for k in range(60)], names=False)
    case.on("data", TooLong(), chunk=2)
    b = bench(case)
    got = b.ended(b.start(settings=RunSettings(max_workers=3)))
    assert got.complete and got[0].n_rows == 2
    nothing_left(b, got)


# --------------------------------------------------------------------------
# An engine with less memory than a run's limits ask for
# --------------------------------------------------------------------------


@pytest.mark.parametrize("engine_bytes", [M, 2 * M, 63 * M, 64 * M, 65 * M, 100 * M, 320 * M])
def test_limits_nobody_gave_are_lowered_to_what_the_engine_has(engine_bytes):
    most = B.allowance(Budgets(), engine_bytes)
    assert most.flight + most.ceiling <= engine_bytes and most.flight >= 1 and most.ceiling >= min(B.READ_WINDOW, engine_bytes // 2)
    assert (most == (256 * M, 64 * M)) is (engine_bytes >= 320 * M)
    case = longer(THREE, rows=300)
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock(),
                         settings=EngineSettings(bytes_in_flight=engine_bytes)) as engine:
        settings = RunSettings(max_workers=4)
        with engine.start(case.query, settings=settings).result(timeout=60) as got:
            assert got.complete and not settings.budgets.given("reply_bytes") and not settings.budgets.given("bytes_in_flight")
            assert engine.supervisor.grants.bytes.peak <= engine_bytes and got._account.outstanding() == {}


def test_limits_that_were_given_are_kept_or_refused_and_the_others_make_room():
    assert B.allowance(Budgets(reply_bytes=64 * M), 100 * M) == (36 * M, 64 * M)
    assert B.allowance(Budgets(bytes_in_flight=80 * M), 100 * M) == (80 * M, 20 * M)
    assert B.allowance(Budgets(reply_bytes=500 * K), 100 * M) == (100 * M - 500 * K, 500 * K)
    for budgets in (Budgets(reply_bytes=64 * M, bytes_in_flight=64 * M), Budgets(reply_bytes=100 * M), Budgets(bytes_in_flight=100 * M)):
        with pytest.raises(PlanLimitError) as refused:
            B.allowance(budgets, 100 * M)
        assert refused.value.issues[0].path == ("engine", "bytes_in_flight")
    assert B.allowance(Budgets(reply_bytes=64 * M), None) == (256 * M, 64 * M)


def test_a_reply_that_is_read_whole_never_passes_what_was_reserved_unnoticed(ceiling):
    """A transport that cannot give a reply as it arrives: the first work's is
    held to the reservation too, and ends naming the limit."""
    ceiling(SHORT)
    case = longer(TWO)
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock()) as engine:
        reads_whole(engine.transport)
        with engine.start(case.query).result(timeout=60) as got:
            one = record(got, "w000002")
            assert one.state == "limit_exceeded" and one.failure.limit == "reply_bytes" and len(one.attempts) == 1


def test_a_given_ceiling_below_the_window_is_all_that_is_held(bench, monkeypatch, path):
    seen, take = [], A.Arrival.take

    def noted(self, piece):
        stop = take(self, piece)
        seen.append(self.most)
        return stop

    monkeypatch.setattr(A.Arrival, "take", noted)
    b = bench(counties(2))
    assert b.ended(b.start(settings=RunSettings(budgets=Budgets(reply_bytes=100 * K)))).complete
    assert seen and max(seen) == (100 * K if path == "as it arrives" else 0)  # a short reply needs no window


@pytest.mark.parametrize("engine_bytes, ends", [(256 * K, "not made"), (M, "refused"), (2 * M, "complete")])
def test_a_run_with_no_limits_of_its_own_is_never_refused_in_their_name(engine_bytes, ends):
    """What somebody gave is the engine's."""
    if ends == "not made":
        with pytest.raises(QueryError, match="bytes_in_flight"):
            EngineSettings(bytes_in_flight=engine_bytes)
        return
    with ReferenceEngine(Scenario(large_case(14_000, n_measures=2, counties=1)), Credential(TEST_KEY), clock=VirtualClock(),
                         settings=EngineSettings(bytes_in_flight=engine_bytes)) as engine:
        run = engine.start(large_case(14_000, n_measures=2, counties=1).query)
        if ends == "complete":
            with run.result(timeout=60) as got:
                assert got.complete and got[0].n_rows == 14_000
            return
        with pytest.raises(PlanLimitError) as info:
            run.result(timeout=60)
    (issue,) = info.value.issues
    assert issue.path == ("engine", "bytes_in_flight") and issue.value == "bytes_in_flight"
    assert "EngineSettings.bytes_in_flight" in issue.message and "budgets." not in issue.message


def test_a_work_that_the_engines_limit_stops_says_so(monkeypatch):
    """A row longer than what the engine left the run; and, given by the run,
    the same limit in the run's name."""
    row = 600 * K
    for engine_bytes, budgets, path in ((M, Budgets(), ("engine", "bytes_in_flight")),
                                        (64 * M, Budgets(bytes_in_flight=512 * K), ("budgets", "bytes_in_flight"))):
        case = county_case({ONE: ["001"]}, geoids=False, names=False)
        header = tuple(c.name for c in case.columns[0])
        case.on("data", Rows(header, [tuple("1" * row if h not in ("state", "county") else ONE if h == "state" else "001" for h in header)]))
        with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock(),
                             settings=EngineSettings(bytes_in_flight=engine_bytes)) as engine:
            with engine.start(case.query, settings=RunSettings(retries=0, budgets=budgets)).result(timeout=60) as got:
                (work,) = [w for w in got.coverage.work if w.work.kind == "data"]
                notice = next(n for n in got.notices if n.code == "plan.too_large")
        assert work.state == "limit_exceeded" and notice.path == path
        for text in (work.failure.reason, notice.message):
            assert ("EngineSettings.bytes_in_flight" in text) is (path[0] == "engine"), text
            assert ("budgets.bytes_in_flight" in text) is (path[0] == "budgets"), text
