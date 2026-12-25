"""The first request that carries the key goes alone: a wrong key costs one,
whatever a run's width, and a key refused later stops what had not gone."""

import pytest

from cendat.contracts import (
    AttemptFinished,
    Budgets,
    RunSettings,
    RunState,
    WorkFinished,
)
from cendat.engine import clock as clock_module
from cendat.engine import inflight
from cendat.testing import Empty, Fatal, Gate, Retryable, Stall, TooLong, tract_case

from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name
from .window_kit import STATES, Bench, counties, leaves, works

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


REFUSED = Fatal(kind="invalid_key", status=302)
WIDE = RunSettings(max_workers=8)


@pytest.mark.parametrize("width", [1, 2, 25])
def test_a_wrong_key_costs_one_request_at_any_width(bench, width):
    case = counties(6)
    case.on("data", *[REFUSED] * 6)
    b = bench(case)
    got = b.ended(b.start(settings=RunSettings(max_workers=width)))
    assert b.sent() == [STATES[0]]
    assert list(works(got).values()) == [("failed", ["refused"])] + [("not_attempted", [])] * 5
    assert {(f.kind, f.cause) for f in got.failures} == {("invalid_key", None), ("not_attempted", "invalid_key")}


@pytest.mark.parametrize("what", ["a remembered plan", "a retry"])
def test_an_earlier_runs_proof_is_not_this_runs(bench, what):
    b = bench(counties(6))
    if what == "a retry":
        b.case.on("data", *[Fatal()] * 6)
        first = b.ended(b.start(settings=WIDE))
        assert len(b.sent()) == 6
    else:
        first = b.engine.plan(b.case.query)
    b.engine.sent.clear()
    b.hold(STATES[0])
    run = (b.engine.retry(first, settings=WIDE) if what == "a retry" else b.start(first, settings=WIDE))
    b.quiet(1)
    assert b.sent() == [STATES[0]]
    b.release(STATES[0])
    assert b.ended(run).complete and len(b.sent()) == 6


def test_a_listing_of_its_own_proves_the_key(bench):
    case, gates = tract_case("44", {"001": 2, "003": 2, "005": 2}), [Gate("one"), Gate("two")]
    case.on("data", *map(Stall, gates))
    b = bench(case)
    b.gates.update(enumerate(gates))
    run = b.start(settings=RunSettings(max_workers=2))
    b.quiet(2)  # the first data request is not the first that carried the key
    for gate in gates:
        gate.release()
    assert b.ended(run).complete


def test_a_run_of_one_request_makes_one_and_takes_no_window(bench):
    b = bench(counties(1))
    asked = []
    ask = b.engine.supervisor.grants.ask
    b.engine.supervisor.grants.ask = lambda r, want, wake: (asked.append(want.keep), ask(r, want, wake))[1]
    assert b.ended(b.start(settings=WIDE)).complete
    assert b.sent() == [STATES[0]] and asked[1:] == [None]  # after the metadata


@pytest.mark.parametrize("first, second", [(Retryable(), STATES[0]), (Fatal(), STATES[1]), (TooLong(), STATES[0])],
                         ids=["to be sent again", "failed for good", "too long"])
def test_what_proves_nothing_lets_only_one_go(bench, first, second):
    """A failure says nothing of the key: the same request again, its two
    halves, or after its last failure the next, go alone too."""
    case, gate = leaves([("001", True), ("003", True)], *[[("001", True)]] * 3), Gate("second")
    b = bench(case)
    b.hold(STATES[0], first)
    case.on("data", Stall(gate), where={"state": second})
    b.gates["second"] = gate
    run = b.start(settings=WIDE)
    b.quiet(1)
    b.release(STATES[0])
    b.quiet(1)
    assert b.sent() == [STATES[0], second]
    gate.release()
    b.ended(run)


def test_a_reply_refused_before_it_was_checked_proves_nothing(bench):
    """A limit refused to hold the body: nobody read it."""
    from cendat.engine import execute as X

    b = bench(counties(4))
    checks, real = [], X._DataCheck.arrived

    def arrived(self, reply, intake, over):
        checks.append(reply.bytes)
        return real(self, reply, intake, "bytes_in_flight" if len(checks) == 1 else over)

    X._DataCheck.arrived = arrived
    try:
        b.hold(STATES[1])
        run = b.start(settings=WIDE)
        b.quiet(1)
        assert b.sent() == list(STATES[:2])
        b.release(STATES[1])
        got = b.ended(run)
    finally:
        X._DataCheck.arrived = real
    assert [s for s, _ in works(got).values()] == ["limit_exceeded"] + ["answered"] * 3


def test_no_content_proves_the_key(bench):
    case = counties(5)
    case.on("data", Empty(), where={"state": STATES[0]})
    b = bench(case)
    for s in STATES[1:4]:
        b.hold(s)
    run = b.start(settings=RunSettings(max_workers=3))
    b.quiet(3)
    for gate in b.gates.values():
        gate.release()
    b.ended(run)


def test_a_key_refused_to_a_later_work_stops_what_earlier_works_had_not_sent(bench):
    """An earlier leaf waits to be sent again, another for a place, and a
    third is out: the refusal of a fourth stops the first two at once; what
    is out is kept."""
    b = bench(counties(9), max_in_flight=3)
    b.hold(STATES[1], Retryable(retry_after=5.0))
    b.hold(STATES[2])
    b.hold(STATES[3], REFUSED)
    b.hold(STATES[4])
    run = b.start(settings=RunSettings(max_workers=8, budgets=Budgets(reply_bytes=8 * 2**20)))
    b.quiet(3)
    b.release(STATES[1])  # it waits for its time; its place goes to the next, and one more waits
    b.quiet(3)
    waiting = b.engine.supervisor.grants.waiting
    assert len(waiting()) == 1
    b.release(STATES[3])
    b.quiet(2)
    assert waiting() == () and b.clock._entries.live and len(b.sent()) == 5
    assert ("w000004", "refused") in [(e.work_id, e.outcome) for e in b.heard(AttemptFinished)]
    b.release(STATES[2])
    b.release(STATES[4])
    got = b.ended(run)
    assert len(b.sent()) == 5 and run.state == RunState.INCOMPLETE and b.clock.monotonic() == 0.0
    seen = works(got)
    assert seen["w000002"] == ("failed", ["retryable"])  # it had been sent: its last failure stands
    assert seen["w000003"][0] == seen["w000005"][0] == "answered" and seen["w000004"] == ("failed", ["refused"])
    assert [seen[f"w00000{k}"] for k in (6, 7, 8, 9)] == [("not_attempted", [])] * 4
    assert [e.work_id for e in b.heard(WorkFinished)] == [f"w00000{k}" for k in range(1, 10)]
    assert got._account.outstanding() == {} and got._account.used("attempts") == 6  # and the metadata


def test_a_key_refused_to_a_later_work_stops_an_earlier_ones_confirmation(bench):
    case = leaves([("001", True)], [("001", True), ("999", False)], [("001", True)], [("001", True)])
    b = bench(case)
    b.hold(STATES[1])
    b.hold(STATES[2], REFUSED)
    run = b.start(settings=RunSettings(max_workers=2))
    b.quiet(2)
    b.release(STATES[2])
    b.quiet(1)
    b.release(STATES[1])
    got = b.ended(run)
    assert b.sent() == list(STATES[:3])
    assert [s for s, _ in works(got).values()] == ["answered", "expanded", "failed", "not_attempted", "not_attempted"]
