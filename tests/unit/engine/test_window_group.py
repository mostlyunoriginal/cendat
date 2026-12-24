"""The window of a run as a promise of the engine: what it keeps behind its
head is held until the head's next grants, so either all of it is promised, or
the run goes one at a time."""

import pytest

from cendat.contracts import (
    Budgets,
    RunSettings,
)
from cendat.engine import clock as clock_module
from cendat.engine import inflight
from cendat.testing import Gate, Stall, county_case, wide_case

from .catalog_support import until
from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name
from .window_kit import STATES, WAIT, Bench, answer, counties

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

    def make(*cases, **kw):
        made.append(Bench(*cases, **kw))
        return made[-1]

    yield make
    for b in made:
        b.close()


K = 2**10
#: A run that may hold three of the largest replies, and an engine that can
#: hold one such run and one reply more: room for one window.
BUDGETS = Budgets(reply_bytes=256 * K, bytes_in_flight=768 * K)
ROOM = dict(bytes_in_flight=1024 * K)
WIDE = RunSettings(max_workers=8, budgets=BUDGETS)


def _two(bench):
    mine, other = counties(8, name="mine"), counties(8, name="other", variables=("B01001_003E",))
    b = bench(mine, other, **ROOM)
    gates = {s: Gate(f"other {s}") for s in STATES[1:4]}
    for s, gate in gates.items():
        other.on("data", Stall(gate), where={"state": s})
        b.gates["other", s] = gate
    return b, other, gates


def test_a_run_whose_window_is_not_promised_goes_one_at_a_time_and_never_waits_for_it(bench):
    b, other, gates = _two(bench)
    for s in STATES[1:4]:
        b.hold(s)
    one = b.start(settings=WIDE)
    b.quiet(3)
    grants = b.engine.supervisor.grants
    assert grants.bytes.promised((one.id, "window")) and grants.bytes.total == 1024 * K
    b.gates[STATES[1],].release()
    b.gates[STATES[2],].release()
    b.quiet(1)  # little of it is used by now: the promise stands while anything of the run's is held
    two = b.start(other.query, settings=WIDE)
    b.quiet(1)
    assert not b.sent(two) and grants.bytes.total == 1024 * K
    b.gates[STATES[3],].release()  # the first run ends, and with it its window
    assert b.ended(one).complete
    b.quiet(3)  # now the second has one
    assert grants.bytes.promised((two.id, "window"))
    for gate in gates.values():
        gate.release()
    assert b.ended(two).complete and grants.bytes.peak <= 1024 * K and grants.bytes.total == 0


def test_a_run_beside_a_window_goes_on_alone_where_there_is_room_for_one(bench):
    """Room for one reply beside the first run's window: the second's requests
    take it one after another, each asked for first as a window's."""
    mine, other = counties(6, name="mine"), counties(6, name="other", variables=("B01001_003E",))
    b = bench(mine, other, bytes_in_flight=1280 * K)
    for s in STATES[1:4]:
        b.hold(s)
    one = b.start(settings=WIDE)
    b.quiet(3)
    asked = []
    grants = b.engine.supervisor.grants
    ask, replace = grants.ask, grants.replace
    grants.ask = lambda r, want, wake: (asked.append(("ask", want.keep)), ask(r, want, wake))[1]
    grants.replace = lambda waiter, want: (asked.append(("replace", want.keep)), replace(waiter, want))[1]
    peak = b.engine.transport.wire.peak(reset=True)
    two = b.start(other.query, settings=WIDE)
    assert b.ended(two).complete and peak == 3
    assert b.engine.transport.wire.peak() == 4  # its own never beside one another
    window = (two.id, "window")
    assert [a for a, keep in asked if a == "replace"] == ["replace"] * 4  # not for the first, before the key was proved, nor for the last, which nothing could go beside
    assert {keep and keep[0] for a, keep in asked if a == "replace"} == {None}
    assert sum(keep is not None and keep[0] == window for a, keep in asked if a == "ask") == 4
    for gate in b.gates.values():
        gate.release()
    assert b.ended(one).complete and grants.bytes.peak <= 1280 * K


def test_the_chunks_of_a_run_that_goes_alone_have_the_promise_of_their_join(bench):
    """At the default budgets: room for one window, and for one join of two
    chunks beside it."""
    mine = counties(5, name="mine")
    other = wide_case(60, {s: ["001", "003"] for s in STATES[:3]}, name="other")
    b = bench(mine, other, bytes_in_flight=512 * K * K)
    want = answer(b.ended(b.start(other.query, settings=RunSettings(max_workers=1))))
    for s in STATES[1:4]:
        b.hold(s)
    one = b.start(settings=RunSettings(max_workers=3))
    b.quiet(3)
    grants, opened = b.engine.supervisor.grants, []
    give = grants._give
    grants._give = lambda w: (opened.append(w.group), give(w))[1]
    two = b.start(other.query, settings=RunSettings(max_workers=8))
    got = b.ended(two)
    assert answer(got) == want
    assert (two.id, "window") not in opened and len({g for g in opened if g is not None}) == 3
    for gate in b.gates.values():
        gate.release()
    assert b.ended(one).complete and grants.bytes.total == 0


def test_two_runs_that_each_keep_bodies_behind_their_heads_never_wait_for_each_other(bench):
    """Bodies of nearly the largest size, and an engine with room for little
    more than one run: without the promise each would keep what the other's
    head waits for."""
    def big(name, variable):
        return county_case({s: ["001"] for s in STATES[:6]}, name=name, variables=(variable,), names=False, geoids=False)

    mine, other = big("mine", "B01001_001E"), big("other", "B01001_003E")
    for case in mine, other:
        (universe,) = case.universes
        universe.rows = [("v" * (80 * K), *row[1:]) for row in universe.rows]
    budgets = Budgets(reply_bytes=100 * K, bytes_in_flight=900 * K)
    b = bench(mine, other, bytes_in_flight=1024 * K)
    heads = []
    for name, case in ("mine", mine), ("other", other):
        heads.append(Gate(name))
        b.gates[name] = heads[-1]
        case.on("data", Stall(heads[-1]), where={"state": STATES[1]})
    runs = [b.start(c.query, settings=RunSettings(max_workers=8, budgets=budgets)) for c in (mine, other)]
    # One of them has its head held with bodies behind it; the other waits, or goes alone.
    assert until(lambda: any(gate.entered for gate in heads), WAIT)
    for gate in heads:
        gate.release()
    assert all(b.ended(run).complete for run in runs)
    assert b.engine.supervisor.grants.bytes.peak <= 1024 * K
