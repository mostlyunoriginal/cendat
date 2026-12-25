"""A run that stops with several requests out: what each work ends as, what is
kept, and that nothing of it is held afterwards."""

import pytest

from cendat.contracts import (
    AttemptFinished,
    Budgets,
    Progress,
    RunSettings,
    RunState,
    WorkFinished,
)
from cendat.engine import clock as clock_module
from cendat.engine import inflight
from cendat.testing import Drop, InternalError, Retryable, TooLong, wide_case

from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name
from .window_kit import STATES, WAIT, Bench, counties, leaves, works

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


GONE = ("cancelled", ["cancelled"])


def _nothing_left(b, got):
    assert got._account.outstanding() == {}
    for gate in b.gates.values():
        gate.release()
    supervisor = b.engine.supervisor
    assert supervisor.wait_until(lambda state, acts: not [a for a in acts if a.kind != "timer"], WAIT), supervisor.snapshot()
    assert supervisor.grants.waiting() == () and supervisor.grants.bytes.total == 0
    assert b.engine._timers.entries() == ()


def _stopped_in_every_state(b, head):
    """A run with a work in each state: committed, out (the head), arrived,
    waiting to be sent again, out, waiting for a place, put off, and not
    begun."""
    b.hold(STATES[1], head)
    b.hold(STATES[3], Retryable(retry_after=50.0))
    b.hold(STATES[4], Retryable(retry_after=1.0))
    for s in STATES[5:7]:
        b.hold(s)
    run = b.start(settings=RunSettings(max_workers=6, budgets=Budgets(reply_bytes=8 * 2**20)))
    b.quiet(3)
    b.release(STATES[3])
    b.quiet(3)
    b.release(STATES[4])
    b.quiet(3)
    waiting = b.engine.supervisor.grants.waiting
    assert waiting() == (f"cendat-send-{run.id}-w000008-1",)
    b.clock.advance(1.0)
    b.quiet(3)
    assert waiting() == (f"cendat-send-{run.id}-w000008-1",) and len(b.sent()) == 7
    return run


def test_a_cancel_keeps_what_arrived_and_ends_every_other_work_once(bench):
    b = bench(counties(10), max_in_flight=3)
    run = _stopped_in_every_state(b, None)
    run.cancel()
    got = b.ended(run)
    assert run.state == RunState.CANCELLED
    assert works(got) == {
        "w000001": ("answered", ["ok"]),
        "w000002": GONE,
        "w000003": ("answered", ["ok"]),  # it had arrived behind the head
        "w000004": ("cancelled", ["retryable"]),
        "w000005": ("cancelled", ["retryable"]),
        "w000006": GONE,
        "w000007": GONE,
        "w000008": ("cancelled", []),
        "w000009": ("cancelled", []),
        "w000010": ("cancelled", []),
    }
    assert got[0].n_rows == 2 and got._account.used("rows") == 2
    ended = [e.work_id for e in b.heard(WorkFinished)]
    assert sorted(ended) == sorted(set(ended)) and len(ended) == 10
    assert b.heard(Progress)[-1].bytes == sum(a.bytes or 0 for w in got.coverage.work for a in w.attempts)
    _nothing_left(b, got)
    b.engine.sent.clear()
    again = b.engine.retry(got).result(timeout=WAIT)
    assert again.complete and set(b.sent()) == set(STATES[:10]) - {STATES[0], STATES[2]}


def test_an_internal_error_names_its_work_and_keeps_a_record_of_every_request(bench):
    b = bench(counties(10), max_in_flight=3)
    run = _stopped_in_every_state(b, InternalError())
    b.release(STATES[1])
    got = b.ended(run)
    assert run.state == RunState.INCOMPLETE
    seen = works(got)
    kinds = {w.work.id: w.failure and w.failure.kind for w in got.coverage.work if w.work.kind == "data"}
    assert seen["w000001"] == ("answered", ["ok"]) and seen["w000002"] == ("failed", ["fatal"])
    assert seen["w000003"] == ("failed", ["cancelled"])  # it had arrived, and was not used
    (arrived,) = [w.attempts[0] for w in got.coverage.work if w.work.id == "w000003"]
    assert arrived.status == 200 and arrived.bytes > 0
    assert seen["w000004"] == seen["w000005"] == ("failed", ["retryable"])
    assert seen["w000006"] == seen["w000007"] == ("failed", ["cancelled"])
    assert {kinds[f"w00000{k}"] for k in range(2, 8)} == {"exception"}
    assert [seen[w] for w in ("w000009", "w000010")] == [("not_attempted", [])] * 2
    assert b.heard(Progress)[-1].bytes == sum(a.bytes or 0 for w in got.coverage.work for a in w.attempts)
    assert got[0].n_rows == got._account.used("rows") == 1
    _nothing_left(b, got)
    assert b.engine.retry(got).result(timeout=WAIT).complete


def test_an_error_of_the_clock_or_the_wait_is_the_heads(bench, monkeypatch):
    b = bench(counties(5))
    b.hold(STATES[1])
    b.hold(STATES[2])
    run = b.start(settings=RunSettings(max_workers=2))
    b.quiet(2)
    real, box = inflight.Mailbox._arrived, []

    def broken(self):
        if not box:
            box.append(self)
            raise OSError("the wait fails")
        return real(self)

    monkeypatch.setattr(inflight.Mailbox, "_arrived", broken)
    b.clock.advance(0.0)
    b.release(STATES[2])
    got = b.ended(run)
    seen = works(got)
    assert seen["w000001"][0] == "answered" and seen["w000002"] == ("failed", ["fatal"])
    assert seen["w000003"] == ("failed", ["cancelled"]) and seen["w000004"] == ("not_attempted", [])
    _nothing_left(b, got)


def test_close_ends_a_run_with_several_out_as_a_cancel_does(bench):
    b = bench(counties(10), max_in_flight=3)
    run = _stopped_in_every_state(b, None)
    for gate in b.gates.values():
        assert not gate.released or gate.entered
    assert b.engine.close(WAIT) == ()
    got = b.ended(run)
    assert run.state == RunState.CANCELLED and works(got)["w000003"] == ("answered", ["ok"])
    assert got._account.outstanding() == {} and b.engine.supervisor.grants.bytes.total == 0


def test_a_cancel_commits_a_reply_that_lacks_a_code_and_ends_its_confirmation(bench):
    case = leaves([("001", True)], [("001", True)], [("001", True), ("003", True), ("999", False)])
    b = bench(case)
    b.hold(STATES[1])
    b.hold(STATES[2], Drop(("003",)))
    run = b.start(settings=RunSettings(max_workers=2))
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(1)
    run.cancel()
    got = b.ended(run)
    seen = works(got)
    assert seen["w000002"] == GONE and seen["w000003"] == ("expanded", ["ok"])
    assert [seen[f"w00000{k}"] for k in (4, 5)] == [("cancelled", [])] * 2
    assert got[0].n_rows == 2 and [p.data for p in got.coverage.partitions if p.id.startswith("p000003.")] == [
        "answered", "unresolved", "unresolved"]
    _nothing_left(b, got)


def test_a_cancel_divides_a_leaf_that_was_too_long_and_asks_for_neither_half(bench):
    b = bench(leaves([("001", True)], [("001", True)], [("001", True), ("003", True)]))
    b.hold(STATES[1])
    b.hold(STATES[2], TooLong())
    run = b.start(settings=RunSettings(max_workers=2))
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(1)
    run.cancel()
    got = b.ended(run)
    seen = works(got)
    assert seen["w000003"][0] == "expanded" and seen["w000004"] == seen["w000005"] == ("cancelled", [])
    assert len(b.sent()) == 3
    _nothing_left(b, got)


@pytest.mark.parametrize("whole", [True, False], ids=["both chunks", "one chunk"])
def test_a_cancel_joins_a_leaf_whose_chunks_are_all_there_and_keeps_a_chunk_that_is_alone(bench, whole):
    b = bench(wide_case(60, {s: ["001", "003"] for s in STATES[:4]}))
    b.hold(STATES[1], chunk=1)
    if not whole:
        b.hold(STATES[2], chunk=2)
    run = b.start(settings=RunSettings(max_workers=2, budgets=Budgets(reply_bytes=64 * 2**20)))  # given: two leaves in parts at once
    b.quiet(1 if whole else 2)
    run.cancel()
    got = b.ended(run)
    (p,) = [p for p in got.coverage.partitions if p.id == "p000003"]
    if whole:
        assert p.data == "answered" and got[0].n_rows == 4 and got[0].fragments == ()
    else:
        assert p.data == "unresolved" and got[0].n_rows == 2 and len(got[0].fragments) == 1
    _nothing_left(b, got)


def test_an_error_of_its_own_behind_the_head_does_not_undo_a_cancel(bench):
    b = bench(counties(5))
    b.hold(STATES[1])
    b.hold(STATES[2], InternalError())
    run = b.start(settings=RunSettings(max_workers=2))
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(1)
    run.cancel()
    got = b.ended(run)
    seen = works(got)
    assert run.state == RunState.CANCELLED and seen["w000002"] == GONE and seen["w000003"] == ("failed", ["fatal"])
    assert seen["w000004"] == ("cancelled", [])
    _nothing_left(b, got)


def test_a_cancel_with_a_check_under_way_waits_for_it_and_records_its_reply(bench, monkeypatch):
    """The check stops at its next step; the run goes on once it has given
    back what it held."""
    import threading

    from cendat.engine import checks as C

    b = bench(counties(4))
    checking, go = threading.Event(), threading.Event()
    real = C.TableCheck.feed

    def feed(self, rows):
        if threading.current_thread().name.endswith("-w000003-1"):
            checking.set()
            assert go.wait(WAIT)
        return real(self, rows)

    monkeypatch.setattr(C.TableCheck, "feed", feed)
    b.hold(STATES[1])
    b.hold(STATES[2])
    run = b.start(settings=RunSettings(max_workers=2))
    b.quiet(2)
    b.gates[STATES[2],].release()
    assert checking.wait(WAIT)
    run.cancel()
    go.set()
    got = b.ended(run)
    (w,) = [w for w in got.coverage.work if w.work.id == "w000003"]
    # The one batch was its last: the check was whole before it met the cancel, or it stopped there.
    assert (w.state, w.attempts[0].status) in (("cancelled", 200), ("answered", 200)) and len(w.attempts) == 1
    assert ("w000002", "cancelled") in [(e.work_id, e.outcome) for e in b.heard(AttemptFinished)]
    _nothing_left(b, got)
