"""The decision that grants a place to send, on its own: every order of grants
and arrivals of small cases, turns, ageing, and the engine's bytes. No engine
and no thread here; the sizes are a few bytes."""

import dataclasses
import random

import pytest

from cendat.engine.budget import Promises
from cendat.engine.scheduler import PASSED_OVER, choose


@dataclasses.dataclass
class Ask:
    """What the decision reads of a waiter."""

    name: str
    turn: int
    seq: int
    ceiling: int = 1
    group: object = None
    promise: int = 0
    passed: int = 0
    cancelled: bool = False
    open: bool = True
    affordable: bool = True


def worst(sends, ceiling, limit):
    """The most a group may hold of the engine: the bodies its run's limit
    lets it keep, and one more being read."""
    return min((sends - 1) * ceiling, limit) + ceiling


# --------------------------------------------------------------------------
# Every order of events: nobody parks for ever, and the limit holds
# --------------------------------------------------------------------------

# One run in a state: the join it is at, chunks arrived, bytes kept, what its
# run reserved for the send that is out (-1: none is), its sends given up on
# that linger, of this join and of earlier ones, how many more may be given up
# on, and how many more times it may be divided.


def explore(decide, *, engine, ceiling, limit, runs, sizes, gives_up=0, divides=0, spare=0):
    """Visit every state. ``runs``: for each, the numbers of chunks of its
    joins (1: a plain leaf). Returns ``(states, parked states, largest
    total)``."""
    start = tuple((0, 0, 0, -1, 0, 0, gives_up, divides) for _ in runs)
    seen, stack, parked, largest = {start}, [start], [], 0

    def chunks(i, run):
        return runs[i][run[0]] if run[0] < len(runs[i]) else 0

    def bytes_of(state):
        """The engine's bytes in ``state``, built as the engine builds them."""
        room = Promises(engine)
        for i, run in enumerate(state):
            at, got, kept, out, lingering, older, _, _ = run
            n = chunks(i, run)
            group = ("g", i, at) if n > 1 else None
            promise = worst(n, ceiling, limit) if n > 1 else 0
            for _ in range(lingering):
                room.take(ceiling, group, promise).linger()
            for amount in ([kept] if kept else []) + ([ceiling] if out >= 0 else []):
                room.take(amount, group, promise)
            if older:
                room.take(older * ceiling)
        return room

    while stack:
        state = stack.pop()
        room = bytes_of(state)
        largest = max(largest, room.total)
        after = []

        def move(i, run):
            after.append(state[:i] + (run,) + state[i + 1:])

        for i, run in enumerate(state):
            at, got, kept, out, lingering, older, may, div = run
            n = chunks(i, run)
            over = (0, 0, -1, 0, lingering + older)  # its join is settled or dropped: everything it kept goes
            if out >= 0:
                for size in sizes:
                    if kept + size > limit:
                        move(i, (at + 1, *over, may, div))  # refused as it arrives, naming the run's limit
                    elif got + 1 == n:
                        move(i, (at + 1, *over, may, div))  # joined
                    else:
                        move(i, (at, got + 1, kept + size, -1, lingering, older, may, div))
                move(i, (at, got, kept, -1, lingering, older, may, div))  # failed: the same chunk is asked for again
                if may:  # given up on: it lingers, and is retried
                    move(i, (at, got, kept, -1, lingering + 1, older, may - 1, div))
                if div and n > 1:  # too long: what was kept goes, and it starts anew
                    move(i, (at, *over, may, div - 1))
            if lingering:  # it returns at last
                move(i, (at, got, kept, out, lingering - 1, older, may, div))
            if older:
                move(i, (at, got, kept, out, lingering, older - 1, may, div))
        waiting = [Ask(str(i), i, i, ceiling, ("g", i, run[0]) if chunks(i, run) > 1 else None,
                       worst(chunks(i, run), ceiling, limit) if chunks(i, run) > 1 else 0)
                   for i, run in enumerate(state) if chunks(i, run) and run[3] < 0]
        for order in (waiting, waiting[::-1]):  # whoever has the first turn
            for turn, ask in enumerate(order):
                ask.turn = turn
            chosen, _ = decide(order, 99, room, spare)
            if chosen is not None:
                i = int(chosen.name)
                at, got, kept, _, *rest = state[i]
                move(i, (at, got, kept, min(ceiling, limit - kept), *rest))
        if not after and any(chunks(i, run) for i, run in enumerate(state)):
            parked.append(state)
        for one in after:
            if one not in seen:
                seen.add(one)
                stack.append(one)
    return len(seen), parked, largest


CASES = {
    "two joins of two": dict(engine=16, ceiling=8, limit=8, runs=((2,), (2,)), sizes=(0, 5, 8)),
    "two joins of four": dict(engine=32, ceiling=8, limit=24, runs=((4,), (4,)), sizes=(0, 5, 8)),
    "three joins of three": dict(engine=40, ceiling=8, limit=32, runs=((3,), (3,), (3,)), sizes=(0, 8)),
    "joins and plain leaves": dict(engine=32, ceiling=8, limit=24, runs=((3, 1, 2), (1, 3, 1), (1, 1)), sizes=(5, 8)),
    "joins larger than their runs": dict(engine=24, ceiling=8, limit=16, runs=((5,), (5,)), sizes=(0, 3, 8)),
    "chunks that linger": dict(engine=32, ceiling=8, limit=16, runs=((3,), (3,)), sizes=(0, 5, 8), gives_up=2),
    "leaves that are divided": dict(engine=32, ceiling=8, limit=16, runs=((3,), (2, 1)), sizes=(5, 8), divides=1),
    "limits smaller than a reply": dict(engine=12, ceiling=8, limit=1, runs=((1, 1), (1, 2)), sizes=(0, 1, 8)),
}


@pytest.mark.parametrize("spare", [0, 8])
@pytest.mark.parametrize("name", CASES)
def test_no_order_of_events_parks_every_run_or_passes_the_limit(name, spare):
    case = CASES[name]
    states, parked, largest = explore(choose, spare=spare, **case)
    assert states > 20 and parked == []
    assert largest <= case["engine"]


def _fits_only(waiters, places, room, spare):
    """A wrong rule: a send needs no more than room for its own reply."""
    for w in sorted(waiters, key=lambda w: w.turn):
        if room.held + w.ceiling <= room.limit:
            return w, ()
    return None, ()


def _one_kept_back(waiters, places, room, spare):
    """A wrong rule: and room for one more reply is kept for the oldest
    group."""
    groups = list(room._groups)
    for w in sorted(waiters, key=lambda w: w.turn):
        back = w.ceiling if groups and w.group != groups[0] else 0
        if room.held + w.ceiling + back <= room.limit:
            return w, ()
    return None, ()


@pytest.mark.parametrize("wrong", [_fits_only, _one_kept_back])
def test_the_exploration_finds_what_a_weaker_rule_does_wrong(wrong):
    _, parked, _ = explore(wrong, **CASES["two joins of four"])
    assert parked


def test_a_lingering_chunk_never_makes_the_total_pass_the_limit():
    """Two groups that fill the engine; a chunk of one lingers. Its bytes stay
    in its group's promise: nothing else is let in on their account."""
    room = Promises(48)
    a = room.take(8, "a", 24)
    room.take(8, "b", 24)
    assert room.total == 48 and room.held == 16
    a.set(5)  # the first chunk is in, and kept
    lingering = room.take(8, "a", 24)
    lingering.linger()
    assert room.total == 48 and not room.fits(1)
    retry = room.take(8, "a", 24)
    assert room.total == 48  # 5 kept, 8 lingering and 8 read again: still inside
    assert not room.fits(8, "a", 24)  # beyond the promise there is no room: it waits for the one that lingers
    lingering.close()
    assert room.fits(8, "a", 24) and room.total == 48
    again = room.take(8, "a", 24)
    again.linger()
    for part in (a, retry):
        part.close()
        part.close()  # safe to repeat
    # The join is over, and one of its sends still out: it counts for itself.
    assert not room.promised("a") and room.total == 24 + 8 and room.peak == 48
    again.close()
    assert room.total == 24


# --------------------------------------------------------------------------
# Turns and ageing
# --------------------------------------------------------------------------


class Queue:
    """Requesters that always want more, served by the decision, with the
    engine's own numbering of turns."""

    def __init__(self, sizes, engine):
        self.count = 0
        self.asks = []
        self.room = Promises(engine)
        for name, size in sizes:
            self.ask(name, size)

    def ask(self, name, size=1, turn=None):
        self.count += 1
        one = Ask(name, self.count if turn is None else turn, self.count, size)
        self.asks.append(one)
        return one

    def grant(self, places=1):
        """The next grant: its ask, off the queue; counted as the queue
        counts it."""
        chosen, stopped = choose(self.asks, places, self.room)
        if chosen is not None:
            self.asks.remove(chosen)
            for one in stopped:
                one.passed += 1
            self.count += 1
            chosen.part = self.room.take(chosen.ceiling, chosen.group, chosen.promise)
        return chosen


@pytest.mark.parametrize("seed", range(20))
def test_a_waiter_is_passed_at_most_once_by_each_other_requester(seed):
    rng = random.Random(seed)
    names = [f"r{i}" for i in range(rng.randint(2, 6))]
    queue = Queue([(n, 1) for n in names], None)
    since = {n: {} for n in names}  # who was granted while each waited
    for step in range(200):
        chosen = queue.grant()
        for other, passed in since.items():
            if other != chosen.name:
                passed[chosen.name] = passed.get(chosen.name, 0) + 1
        assert all(n <= 1 for n in since[chosen.name].values()), (step, chosen.name, since[chosen.name])
        since[chosen.name] = {}
        queue.ask(chosen.name, turn=queue.count)
        if rng.random() < 0.1 and len(names) < 9:  # a newcomer goes behind whoever waits
            names.append(f"r{len(names)}")
            since[names[-1]] = {}
            queue.ask(names[-1])


def test_the_oldest_of_one_requester_goes_first_and_a_stopped_host_stops_nobody_else():
    queue = Queue([], None)
    a, b = queue.ask("a", turn=1), queue.ask("a", turn=1)
    other = queue.ask("b", turn=2)
    a.open = False  # its host asked for a pause
    assert [queue.grant().seq for _ in range(2)] == [b.seq, other.seq]
    assert queue.grant() is None and a.passed == 0  # it does not age: it stops nobody
    a.open = True
    assert queue.grant() is a and queue.grant() is None
    assert choose([Ask("x", 1, 1)], 0, Promises(None)) == (None, ())
    assert choose([Ask("x", 1, 1, cancelled=True)], 1, Promises(None)) == (None, ())


def test_a_large_request_is_not_starved_by_small_ones():
    queue = Queue([], 10)
    small = [queue.ask("small", 2) for _ in range(3)]
    out = [queue.grant() for _ in small]
    large = queue.ask("large", 8, turn=0)
    grants = 0
    while True:
        queue.ask("small", 2)
        chosen = queue.grant()
        if chosen is None:
            break  # held back, though a small one would fit
        assert chosen is not large
        grants += 1
        out.append(chosen)
        out.pop(0).part.close()
        assert grants <= PASSED_OVER
    assert grants == PASSED_OVER and large.passed == PASSED_OVER and queue.room.held <= 8
    while queue.grant() is not large:
        out.pop(0).part.close()
    assert queue.room.held <= 10
    assert queue.grant() is None  # and the small ones have no room now


def test_an_overdue_waiter_never_holds_back_what_a_group_was_promised():
    queue = Queue([], 20)
    queue.room.take(4, "join", 12)
    late = queue.ask("large", 10, turn=0)
    late.passed = PASSED_OVER
    small, chunk = queue.ask("small", 2), queue.ask("run", 8)
    chunk.group, chunk.promise = "join", 12
    assert queue.grant() is chunk and late.passed == PASSED_OVER
    assert queue.grant() is None and small in queue.asks
    queue.asks.remove(late)  # withdrawn: nothing is held back any more
    assert queue.grant() is small


def test_a_new_group_leaves_a_spare_only_beside_another():
    room = Promises(20)
    first = Ask("a", 1, 1, 8, "a", 16)
    assert choose([first], 1, room, 8)[0] is first
    room.take(8, "a", 10)
    second = Ask("b", 1, 1, 8, "b", 10)
    assert choose([second], 1, room, 8)[0] is None  # it would fit, with nothing left for anyone else
    assert choose([second], 1, room, 0)[0] is second
    assert choose([Ask("c", 1, 1, 8)], 1, room, 8)[0] is not None


def test_promises_without_a_limit_only_count():
    room = Promises(None)
    part = room.take(7)
    assert room.fits(10**18) and room.total == room.held == 7
    part.close()
    part.set(5)  # closed: it counts for nothing whatever is said of it
    assert room.total == 0 and not room.promised(None)
