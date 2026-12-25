"""A run with several requests out: how many, in which order they are
committed, what never waits, and what waits for what.

Every interleaving is made with gates; a test looks only once every owner is
parked with nothing to do, and no wait is for a time that passes by itself."""

import dataclasses

import pytest

from cendat.contracts import (
    AttemptFinished,
    Budgets,
    Progress,
    RetryScheduled,
    RunSettings,
    RunState,
    WorkAdded,
    WorkFinished,
)
from cendat.engine import clock as clock_module
from cendat.engine import inflight
from cendat.engine.execute import _Execution
from cendat.engine.scheduler import Grants
from cendat.testing import (
    Drop,
    Empty,
    Fatal,
    Fault,
    InternalError,
    Retryable,
    ReversingTransport,
    TooLong,
    WorldHarness,
    county_case,
    wide_case,
)

from .catalog_support import until
from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name
from .test_expansion import COUNTIES, wide_query
from .window_kit import STATES, WAIT, Bench, answer, counties, leaves, works

#: Its runs have the widths they ask for, whatever width the suite is run at.
OWN_WIDTH = True
pytestmark = pytest.mark.usefixtures("delayed_threads")


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    """Every periodic look an hour away: what goes on was woken."""
    monkeypatch.setattr(inflight, "_RECHECK", 3600.0)
    monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)


@pytest.fixture
def bench():
    made = []

    def make(case, **kw):
        made.append(Bench(case, **kw))
        return made[-1]

    yield make
    for b in made:
        b.close()


def wide(n, **kw):
    return RunSettings(max_workers=n, **kw)


# --------------------------------------------------------------------------
# How many
# --------------------------------------------------------------------------


@pytest.mark.parametrize("width", [1, 7, 256])
def test_a_run_wants_as_many_requests_at_once_as_its_settings_say(width):
    run = _Execution.__new__(_Execution)
    run.settings = RunSettings(max_workers=width)
    assert run.width == width


@pytest.mark.parametrize("width, out", [(1, 1), (2, 2), (3, 3), (25, 4)])
def test_as_many_requests_are_out_as_the_run_may_have_and_its_memory_lets(bench, width, out):
    """At the default budgets four replies of the largest size fit at once."""
    b = bench(counties(8))
    for s in STATES[1:8]:
        b.hold(s)
    run = b.start(settings=wide(width))
    b.quiet(out)
    assert b.sent() == list(STATES[:1 + out])  # the first went alone, and was answered
    for gate in b.gates.values():
        gate.release()
    assert b.ended(run).complete and b.engine.transport.wire.peak() == out


def test_smaller_replies_let_more_requests_out(bench):
    b = bench(counties(9))
    for s in STATES[1:9]:
        b.hold(s)
    run = b.start(settings=wide(25, budgets=Budgets(reply_bytes=8 * 2**20)))
    b.quiet(8)
    for g in b.gates.values():
        g.release()
    assert b.ended(run).complete


# --------------------------------------------------------------------------
# The order of the plan
# --------------------------------------------------------------------------


def _reversed(b, run, held):
    """Release what is held, the newest first, each once nothing else moves."""
    while held:
        b.quiet(len(held))
        b.release(held.pop())


def _alone(bench, make, **settings):
    b = bench(make())
    return answer(b.ended(b.start(settings=wide(1, **settings))))


def test_replies_that_come_in_reverse_are_committed_in_the_order_of_the_plan(bench):
    make = lambda: counties(4)  # noqa: E731
    b = bench(make())
    for s in STATES[1:4]:
        b.hold(s)
    run = b.start(settings=wide(3))
    _reversed(b, run, list(STATES[1:4]))
    got = b.ended(run)
    assert [e.work_id for e in b.heard(WorkFinished)] == ["w000001", "w000002", "w000003", "w000004"]
    assert answer(got) == _alone(bench, make)


def _split():
    case = leaves([("001", True)], [("001", True), ("003", True), ("999", False)], [("001", True)], [("001", True)])
    case.on("data", Drop(("003",)), where={"state": STATES[1]})
    return case


def test_the_confirmations_of_a_split_stand_before_what_was_sent_before_them(bench):
    case = _split()
    case.rules.clear()
    b = bench(case)
    for s in STATES[1:4]:
        b.hold(s, Drop(("003",)) if s == STATES[1] else None)
    run = b.start(settings=wide(3))
    b.quiet(3)
    b.release(STATES[3])
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(1)
    assert len(b.heard(WorkFinished)) == 1  # both wait behind the leaf that is out
    b.release(STATES[1])
    got = b.ended(run)
    added = b.heard(WorkAdded)[0].work
    assert len(added) == 2
    done = [e.work_id for e in b.heard(WorkFinished)]
    assert done == ["w000001", "w000002", *added, "w000003", "w000004"]
    assert answer(got) == _alone(bench, _split)


def test_both_halves_of_a_divided_leaf_stand_before_what_was_sent_before_them(bench):
    def make():
        case = leaves([("001", True)], [("001", True), ("003", True)], [("001", True)])
        case.on("data", TooLong(), where={"state": STATES[1]}, codes=("001", "003"))
        return case

    case = make()
    case.rules.clear()
    b = bench(case)
    b.hold(STATES[1], TooLong())
    b.hold(STATES[2])
    run = b.start(settings=wide(3))
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(1)
    b.release(STATES[1])
    got = b.ended(run)
    assert [e.work_id for e in b.heard(WorkFinished)][-1] == "w000003"
    want = _alone(bench, make)
    assert answer(got) == want and want["complete"]


def test_the_chunks_of_a_leaf_go_one_after_another_and_its_join_waits_for_the_plan(bench):
    make = lambda: wide_case(60, {s: ["001", "003"] for s in STATES[:4]})  # noqa: E731
    b = bench(make())
    for s in STATES[1:3]:
        b.hold(s, chunk=1)
        b.hold(s, chunk=2)
    run = b.start(settings=wide(4, budgets=Budgets(reply_bytes=64 * 2**20)))  # given: see test_streams for the default
    b.quiet(2)
    assert b.sent().count(STATES[1]) == b.sent().count(STATES[2]) == 1
    b.release(STATES[2], ("chunk", 1))
    b.quiet(2)
    assert b.sent().count(STATES[2]) == 2
    b.release(STATES[2], ("chunk", 2))  # the later leaf is whole, and its join still waits
    b.quiet(1)
    assert not [e for e in b.heard(WorkFinished) if e.work_id in ("w000007", "w000008", "w000009")]
    b.release(STATES[1], ("chunk", 1))
    b.release(STATES[1], ("chunk", 2))
    got = b.ended(run)
    assert answer(got) == _alone(bench, make)


def test_a_chunk_that_was_too_long_lets_none_of_its_leaf_be_sent_after_it(bench, monkeypatch):
    end, retired = _Execution._end, []

    def ended(self, ws, state, **kw):
        if kw.get("retired"):
            retired.append(ws.work.id)
            assert ws.work.id not in self.hand  # nothing of a divided leaf can still come
        return end(self, ws, state, **kw)

    monkeypatch.setattr(_Execution, "_end", ended)
    codes = {s: ["001", "003"] for s in STATES[:3]}
    b = bench(county_case(codes, codes=codes, variables=[f"B{k:05d}_001E" for k in range(60)], names=False))
    b.hold(STATES[1], chunk=1)
    b.hold(STATES[2], TooLong(), chunk=1)
    run = b.start(settings=wide(4, budgets=Budgets(reply_bytes=64 * 2**20)))
    b.quiet(2)
    b.release(STATES[2], ("chunk", 1))
    b.quiet(1)
    assert b.sent().count(STATES[2]) == 1  # its second chunk would be retired by the division
    b.release(STATES[1], ("chunk", 1))
    b.ended(run)
    assert retired == ["w000008", "w000009"]


# --------------------------------------------------------------------------
# The bounds
# --------------------------------------------------------------------------


def test_no_more_wait_behind_the_head_than_twice_the_requests_that_fit(bench):
    b = bench(counties(20))
    head = b.hold(STATES[1])
    run = b.start(settings=wide(25))
    b.quiet(1)
    assert b.sent() == list(STATES[:10])  # the first; the head; eight behind it
    assert len(b.heard(WorkFinished)) == 1
    head.release()
    got = b.ended(run)
    assert got.complete and b.sent() == list(STATES[:20])


def test_the_bodies_behind_the_head_leave_it_room(bench):
    """Room for three of the largest replies: with two bodies of nearly that
    size behind the head there is room for the head's, and for no other."""
    b = bench(counties(12, each=40))
    size = max(a.bytes for w in b.engine.start(b.case.query, settings=wide(1)).result(timeout=WAIT).coverage.work for a in w.attempts)
    b.engine.sent.clear()
    b.hold(STATES[1], Retryable())
    budgets = Budgets(reply_bytes=size + 10, bytes_in_flight=3 * (size + 10))
    run = b.start(settings=wide(25, budgets=budgets))
    b.quiet(1)
    assert b.sent() == list(STATES[:4])  # a third body behind would leave too little for the head
    b.release(STATES[1])  # it must be sent again, and has its room
    got = b.ended(run)
    assert got.complete and b.sent()[4] == STATES[1]


BOUNDS = [
    ("batches", Fault("data", "withhold", withhold=("003",), times=1), {}),
    ("tracts_two_states", Fault("data", "fail", times=2, skip=2), dict(reply_bytes=2**20)),
    ("large", None, {}),
    ("large", None, dict(reply_bytes=2**20, bytes_in_flight=6 * 2**20)),
    ("large", None, dict(reply_bytes=2**20, bytes_in_flight=6 * 2**20, retained_bytes=5 * 2**20)),
    (wide_query([*COUNTIES, "999"]), None, dict(reply_bytes=2**20)),
    ("app", None, {}),
]


@pytest.mark.parametrize("query, fault, budgets", BOUNDS, ids=lambda x: x if isinstance(x, str) else "")
@pytest.mark.parametrize("width", [2, 8])
def test_the_bounds_hold_each_time_the_run_parks_and_the_choice_changes_nothing(monkeypatch, query, fault, budgets, width):
    passes, take, choose, start = [], _Execution._take, _Execution._choose, _Execution._open

    def taking(self):
        hands, b, account = list(self.hand.values()), self.settings.budgets, self.account
        fitting = max(1, min(width, b.bytes_in_flight // b.reply_bytes))
        assert sum(not h.arrived for h in hands) <= width
        assert len(hands) - 1 <= 2 * fitting
        assert sum(h.state == "asked" for h in hands) <= 1 and self.ctx.mailbox.requester.waiting <= 1
        assert self.width == 1 or not self.window or sum(c[0] for c in self._claims().values()) <= b.bytes_in_flight
        assert account.used("retained_bytes") + account.reserved("retained_bytes") <= b.retained_bytes
        assert self.line[0].work.id in self.hand or self.clearing  # the head is never left waiting for a turn
        passes.append(len(hands))
        take(self)

    def choosing(self):
        def seen():
            return ([ws.work.id for ws in self.line], {k: (h.state, h.shared) for k, h in self.hand.items()}, self.window,
                    self.clearing, self.next_work, len(self.order), self.ctx.mailbox.asks)

        before = seen()
        chosen = choose(self)
        assert seen() == before
        return chosen

    def opening(self, ws, *, behind=False, **kw):
        if not behind:  # a head that is not in hand finds a free slot
            assert sum(not h.arrived for h in self.hand.values()) < width
        start(self, ws, behind=behind, **kw)

    give, whole = Grants._give, []

    def giving(self, waiter):
        given = give(self, waiter)
        if given and waiter.group is not None and waiter.group[1] == "window":
            whole.append(waiter.grant._reserved == waiter.want.ceiling)  # never only what was left
        return given

    monkeypatch.setattr(Grants, "_give", giving)
    monkeypatch.setattr(_Execution, "_take", taking)
    monkeypatch.setattr(_Execution, "_choose", choosing)
    monkeypatch.setattr(_Execution, "_open", opening)
    h = WorldHarness(transport=ReversingTransport)
    try:
        if fault is not None:
            h.inject(dataclasses.replace(fault))
        with h.engine.start(h.query(query) if isinstance(query, str) else query,
                            settings=RunSettings(max_workers=width, budgets=Budgets(**budgets))).result(timeout=60) as got:
            assert got._account.outstanding() == {} and not [f for f in got.failures if f.kind == "exception"], got.failures
    finally:
        h.close()
    assert all(whole) and (whole or not isinstance(query, str))
    assert max(passes) > 1 or not isinstance(query, str)  # one leaf in chunks has nothing to go beside it


@pytest.mark.parametrize("lacks", [False, True], ids=["whole", "without a code"])
def test_a_reply_behind_the_head_that_will_ask_for_more_keeps_room_for_it(bench, lacks):
    """Room for three of the largest replies: the head's, one more, and the
    confirmation's, when there will be one."""
    b = bench(leaves(*[[("001", True)]] * 2, [("001", True), ("003", True)], *[[("001", True)]] * 4))
    b.hold(STATES[1])
    b.hold(STATES[2], Drop(("003",)) if lacks else None)
    b.hold(STATES[3])
    b.hold(STATES[4])
    run = b.start(settings=wide(8, budgets=Budgets(reply_bytes=8 * 2**20, bytes_in_flight=25 * 2**20)))
    b.quiet(3)
    b.release(STATES[2])
    b.quiet(2 if lacks else 3)
    assert len(b.sent()) == (4 if lacks else 5)
    for gate in b.gates.values():
        gate.release()
    assert b.ended(run).complete


# --------------------------------------------------------------------------
# The head is never kept waiting by what is behind it
# --------------------------------------------------------------------------


def test_a_head_that_must_be_sent_again_does_not_stop_the_others_at_once(bench):
    b = bench(counties(20))
    b.hold(STATES[1], Retryable(retry_after=30.0))
    b.hold(STATES[2])
    run = b.start(settings=wide(4))
    b.quiet(2)
    b.release(STATES[1])
    b.quiet(1)
    assert b.clock.monotonic() == 0.0  # a request is out: time stands still
    assert [e.work_id for e in b.heard(RetryScheduled)] == ["w000002"]
    assert b.sent() == list(STATES[:10])
    b.release(STATES[2])
    got = b.ended(run)
    assert got.complete and b.clock.monotonic() == 30.0 and b.sent()[10] == STATES[1]


def test_the_head_takes_the_place_another_work_of_its_run_was_waiting_for(bench):
    """Two places, both taken, and one work waits for the next. The head's
    turn to be sent again comes: it has the entry, and what waited goes after
    it, its count kept."""
    b = bench(counties(6), max_in_flight=2)
    b.hold(STATES[1], Retryable(retry_after=1.0))
    for s in STATES[2:5]:
        b.hold(s)
    run = b.start(settings=wide(4))
    waiting = b.engine.supervisor.grants.waiting
    b.quiet(2)
    assert waiting() == (f"cendat-send-{run.id}-w000004-1",)
    b.release(STATES[1])  # its place goes to the one that waited, and the next asks
    b.quiet(2)
    assert waiting() == (f"cendat-send-{run.id}-w000005-1",)
    b.clock.advance(1.0)
    b.quiet(2)
    assert waiting() == (f"cendat-send-{run.id}-w000002-2",)
    b.release(STATES[2])
    assert until(lambda: b.sent()[4:5] == [STATES[1]], WAIT)
    for gate in b.gates.values():
        gate.release()
    got = b.ended(run)
    assert got.complete and got._account.used("attempts") == len(b.engine.sent) + 1 == 8  # and the metadata
    assert b.engine.transport.wire.peak() == 2 and got._account.outstanding() == {}


def test_a_work_that_becomes_the_head_while_it_waits_for_its_time_goes_first(bench):
    b = bench(counties(7), max_in_flight=2)
    b.hold(STATES[1])
    b.hold(STATES[2], Retryable(retry_after=1.0))
    for s in STATES[3:5]:
        b.hold(s)
    run = b.start(settings=wide(4))
    waiting = b.engine.supervisor.grants.waiting
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(2)
    b.release(STATES[1])
    b.quiet(2)
    assert waiting() == (f"cendat-send-{run.id}-w000006-1",)
    b.clock.advance(1.0)
    b.quiet(2)
    assert waiting() == (f"cendat-send-{run.id}-w000003-2",)
    b.release(STATES[3])
    b.release(STATES[4])
    got = b.ended(run)
    assert got.complete and works(got)["w000003"] == ("answered", ["retryable", "ok"])


def test_a_work_put_off_that_becomes_the_head_takes_the_entry_of_the_one_that_waits(bench):
    b = bench(counties(6), max_in_flight=2)
    b.hold(STATES[1])
    b.hold(STATES[2], Retryable(retry_after=1.0))
    b.hold(STATES[3])
    run = b.start(settings=wide(4))
    waiting = b.engine.supervisor.grants.waiting
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(2)
    b.clock.advance(1.0)
    b.quiet(2)
    b.engine.set_sends_limit(1)  # the place the head gives back is nobody's
    b.release(STATES[1])
    b.quiet(1)
    assert waiting() == (f"cendat-send-{run.id}-w000003-2",)
    b.release(STATES[3])
    got = b.ended(run)
    assert got.complete and b.sent()[4] == STATES[2]


def test_a_retry_behind_the_head_waits_its_turn_when_another_work_asks(bench):
    b = bench(counties(6), max_in_flight=2)
    b.hold(STATES[1])
    b.hold(STATES[2], Retryable(retry_after=1.0))
    b.hold(STATES[3])
    run = b.start(settings=wide(4))
    waiting = b.engine.supervisor.grants.waiting
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(2)
    assert waiting() == (f"cendat-send-{run.id}-w000005-1",)
    b.clock.advance(1.0)
    b.quiet(2)
    assert waiting() == (f"cendat-send-{run.id}-w000005-1",)  # one entry a run, and this one had it
    b.release(STATES[3])
    b.quiet(1)
    assert b.sent()[4:] == [STATES[4], STATES[2], STATES[5]]  # then the retry, before what is new
    b.release(STATES[1])
    got = b.ended(run)
    assert got.complete and works(got)["w000003"] == ("answered", ["retryable", "ok"])
    assert got._account.outstanding() == {} and got._account.used("attempts") == 8  # and the metadata


# --------------------------------------------------------------------------
# What never waits
# --------------------------------------------------------------------------


def test_a_deadline_behind_the_head_acts_at_once(bench):
    b = bench(counties(3))
    b.hold(STATES[1])
    b.hold(STATES[2])
    run = b.start(settings=wide(3, timeout=5.0, deadline=5.0, retries=1))
    b.quiet(2)
    b.clock.advance(3.0)
    b.release(STATES[1])  # the head changes, and another is sent at 3
    b.quiet(1)
    b.clock.advance(3.0)
    got = b.ended(run)
    assert got.complete and works(got)["w000003"][1] == ["retryable", "ok"]
    assert [e.work_id for e in b.heard(RetryScheduled)] == ["w000003"] and b.clock.monotonic() >= 7.0


def test_a_failure_behind_the_head_is_recorded_and_tried_again_at_once(bench):
    b = bench(counties(3))
    head = b.hold(STATES[1])
    b.hold(STATES[2], Retryable(retry_after=0.0)).release()
    run = b.start(settings=wide(3))
    b.quiet(1)
    assert b.sent() == [STATES[0], STATES[1], STATES[2], STATES[2]]
    assert [(e.work_id, e.outcome) for e in b.heard(AttemptFinished)] == [("w000001", "ok"), ("w000003", "retryable")]
    assert len(b.heard(WorkFinished)) == 1
    head.release()
    got = b.ended(run)
    assert got.complete
    seen = b.heard(object)
    assert all(x.at <= y.at for x, y in zip(seen, seen[1:]))
    assert b.heard(Progress)[-1].done == b.heard(Progress)[-1].total == 3


def test_an_error_of_a_later_work_waits_for_its_turn(bench):
    """What stands before it is committed first, as when one goes at a time;
    and nothing more is sent, for nothing behind it could be used."""
    b = bench(counties(8))
    b.hold(STATES[1])
    b.hold(STATES[2], InternalError())
    run = b.start(settings=wide(2))
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(1)
    assert b.sent() == list(STATES[:3]) and run.state == RunState.EXECUTING
    b.release(STATES[1])
    got = b.ended(run)
    assert run.state == RunState.INCOMPLETE
    seen = works(got)
    assert seen["w000001"][0] == seen["w000002"][0] == "answered"
    assert seen["w000003"] == ("failed", ["fatal"])
    assert got._account.outstanding() == {}


def test_a_last_failure_of_a_later_work_is_committed_in_its_turn(bench):
    def make():
        case = counties(4)
        case.on("data", Fatal(), where={"state": STATES[2]})
        case.on("data", Empty(), where={"state": STATES[3]})
        return case

    b = bench(make())
    head = b.hold(STATES[1])
    run = b.start(settings=wide(4))
    b.quiet(1)
    assert len(b.heard(WorkFinished)) == 1
    head.release()
    assert answer(b.ended(run)) == _alone(bench, make)


# --------------------------------------------------------------------------
# A result put back to before the last step
# --------------------------------------------------------------------------


def test_a_restore_goes_back_one_commit_whatever_had_arrived_behind_it(bench, monkeypatch):
    from cendat.engine import execute as X

    b = bench(counties(4))
    build, tries = X._Execution._build, []

    def reject(self, *args, **kw):
        made = build(self, *args, **kw)
        if made[0].n_rows > 3:
            tries.append(made[0].n_rows)
            assert self.hand == {} and self.account.outstanding() == {}
            made.close()
            raise MemoryError("the last leaf cannot be published")
        return made

    monkeypatch.setattr(X._Execution, "_build", reject)
    b.hold(STATES[1])
    b.hold(STATES[2])
    run = b.start(settings=wide(4))
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(1)
    b.release(STATES[1])
    got = b.ended(run)
    assert tries == [4, 4] and got[0].n_rows == 3
    assert [s for s, _ in works(got).values()] == ["answered"] * 3 + ["failed"]
    assert got._account.used("rows") == 3 and got._account.outstanding() == {}


# --------------------------------------------------------------------------
# Runs beside each other, and time
# --------------------------------------------------------------------------


def test_two_runs_share_the_places_in_turn_whatever_their_widths(bench):
    """Each has one entry in the queue at a time, and none of them is passed
    more than once by the other run."""
    b = bench(counties(12), max_in_flight=2)
    grants, order, since = b.engine.supervisor.grants, [], {}
    real_ask, real_give = grants.ask, grants._give

    def ask(requester, want, wake):
        assert requester.waiting == 0
        since[want.name] = len(order)
        return real_ask(requester, want, wake)

    def give(waiter):
        order.append((waiter.requester.name, waiter.want.name))
        return real_give(waiter)

    grants.ask, grants._give = ask, give
    b.hold(STATES[1])
    b.hold(STATES[2])
    one = b.start(settings=wide(8))
    b.quiet(2)
    two = b.start(settings=wide(3))
    b.quiet(2)
    for gate in b.gates.values():
        gate.release()
    assert b.ended(one).complete and b.ended(two).complete
    for at, (run, name) in enumerate(order):
        assert sum(other != run for other, _ in order[since[name]:at]) <= 1, (name, order)
    assert {run for run, _ in order} == {one.id, two.id}


def test_waits_of_several_works_end_each_at_its_time(bench):
    b = bench(counties(4))
    for s, after in zip(STATES[1:4], (7.0, 2.0, 4.0)):
        b.case.on("data", Retryable(retry_after=after), where={"state": s})
    run = b.start(settings=wide(4))
    got = b.ended(run)
    assert got.complete and b.clock.monotonic() == 7.0  # one after another they are thirteen
    at = {w.work.id: w.attempts[1].at for w in got.coverage.work if len(w.attempts) == 2}
    assert at == {"w000002": 7.0, "w000003": 2.0, "w000004": 4.0}
