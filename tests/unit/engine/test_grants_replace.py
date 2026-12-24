"""An entry of the queue for places that comes to stand for another send of
its requester: what is kept, and what can never happen."""

import random
import threading

import pytest

from cendat.contracts import PlanLimitError
from cendat.contracts.transport import HostThrottle
from cendat.engine.budget import Account
from cendat.engine.inflight import Mailbox
from cendat.engine.scheduler import PASSED_OVER, Place

from .test_grants import API, WAIT, _end, kit, no_net  # noqa: F401 - the fixtures, by name


def _run(k, name, limit=100):
    """A run's requester, and how it asks."""
    account = Account({"bytes_in_flight": limit})
    requester = k.requester(name, limit=limit)

    def want(send, ceiling=1, keep=None, place=None):
        w = k.want(send, ceiling=ceiling, keep=keep)
        w.account, w.place = account, place
        return w

    def ask(send, **kw):
        return k.g.ask(requester, want(send, **kw), threading.Event())

    return requester, account, want, ask


def _nothing_left(k, *accounts):
    assert k.g.waiting() == () and k.s.count("send") == 0 and k.g.bytes.total == 0
    assert all(a.outstanding() == {} for a in accounts)


def test_the_replacement_has_the_turn_and_no_other_requester_goes_before_it(kit):
    """Asking anew and withdrawing would grant the older entry, turn the run
    to the back, and give the place to the other."""
    k = kit(2)
    k.hosts.said[API] = HostThrottle(limit=1)
    a, account, want, ask = _run(k, "a")
    b, other, _, ask_b = _run(k, "b")
    busy, behind, head_b = ask("a busy"), ask("a behind"), ask_b("b head")
    assert (busy.state, behind.state, head_b.state) == ("granted", "waiting", "waiting")
    turn = a.turn
    k.hosts.said[API] = HostThrottle(limit=2)  # there is room for one more, and nobody has looked yet
    head = k.g.replace(behind, want("a head"))
    assert (behind.state, head.state, head_b.state) == ("withdrawn", "granted", "waiting")
    assert a.turn > turn and a.waiting == 0 and b.waiting == 1
    for w in head, head_b, busy:
        k.g.withdraw(w)
    _nothing_left(k, account, other)


def test_turn_and_age_are_kept_while_it_goes_on_waiting(kit):
    k = kit(1)
    a, account, want, ask = _run(k, "a")
    b, other, _, ask_b = _run(k, "b")
    busy = ask_b("busy")
    first, second, later = ask("a1"), ask("a2"), ask_b("b1")
    first.passed = 3
    turn = a.turn
    new = k.g.replace(first, want("a1 again"))
    assert (a.turn, a.waiting, new.seq, new.passed, new.state) == (turn, 2, first.seq, 3, "waiting")
    assert k.g.waiting() == ("a1 again", "a2", "b1") and new.wake is first.wake
    _end(k, busy)
    assert (new.state, second.state, later.state) == ("granted", "waiting", "waiting")
    for w in new, second, later:
        k.g.withdraw(w)
    _nothing_left(k, account, other)


def test_an_overdue_entry_stays_overdue(kit):
    k = kit(8, room=10)
    a, account, want, ask = _run(k, "a")
    b, other, _, ask_b = _run(k, "b")
    holds, big = ask_b("holds", ceiling=6), ask("big", ceiling=8)
    assert (holds.state, big.state) == ("granted", "waiting")
    big.passed = PASSED_OVER
    new = k.g.replace(big, want("big again", ceiling=8))
    small = ask_b("small")
    assert (new.passed, new.state, small.state) == (PASSED_OVER, "waiting", "waiting")  # it holds back what is behind it
    for w in new, small, holds:
        k.g.withdraw(w)
    _nothing_left(k, account, other)


@pytest.mark.parametrize("state", ["granted", "taken", "withdrawn", "refused"])
def test_an_entry_that_waits_no_more_is_left_as_it_is(kit, state):
    k = kit(1)
    a, account, want, ask = _run(k, "a")
    busy = ask("busy")
    entry = busy if state in ("granted", "taken") else ask("entry")
    grant = k.g.take(entry) if state == "taken" else None
    if state == "withdrawn":
        k.g.withdraw(entry)
    if state == "refused":
        for token in k.s.begin_close():
            token.cancel()
    sends = k.s.count("send")
    assert k.g.replace(entry, want("too late")) is None
    assert entry.state == state and k.s.count("send") == sends and "too late" not in k.g.waiting()
    if grant is not None:
        grant.abandon()
    for w in entry, busy:
        k.g.withdraw(w)
    _nothing_left(k, account)


def test_the_replaced_entry_is_nobodys_any_more_and_close_refuses_the_new_one(kit):
    k = kit(1)
    a, account, want, ask = _run(k, "a")
    busy, old = ask("busy"), ask("old")
    new = k.g.replace(old, want("new"))
    k.g.withdraw(old)
    assert k.g.replace(old, want("again")) is None
    assert k.g.waiting() == ("new",) and a.waiting == 1
    for token in k.s.begin_close():
        token.cancel()
    assert (old.state, new.state, new.wake.is_set()) == ("withdrawn", "refused", True)
    for w in new, busy:
        k.g.withdraw(w)
    _nothing_left(k, account)


def test_what_could_never_be_held_is_refused_and_the_entry_still_waits(kit):
    k = kit(1, room=10)
    a, account, want, ask = _run(k, "a")
    busy, old = ask("busy"), ask("old")
    with pytest.raises(PlanLimitError):
        k.g.replace(old, want("huge", ceiling=11))
    assert old.state == "waiting" and k.g.waiting() == ("old",)
    for w in old, busy:
        k.g.withdraw(w)
    _nothing_left(k, account)


def test_a_paused_entry_that_is_replaced_keeps_one_place(kit):
    """A grant that met a pause was given back and waits again where it stood:
    whoever takes its entry over stands there too, and its charge is one."""
    k = kit(1)
    a, account, want, ask = _run(k, "a")
    b, other, _, ask_b = _run(k, "b")
    paused = ask("paused")
    grant = k.g.take(paused)
    waits = ask_b("b1")
    place = grant.place
    k.hosts.said[API] = HostThrottle(pause_until=5.0, version=1)
    grant.abandon()
    again = ask("paused", place=place)
    assert (again.state, again.until, a.turn, again.seq) == ("waiting", 5.0, place.turn, place.seq)
    head = k.g.replace(again, want("head"))
    assert (a.turn, a.waiting, head.seq, head.until) == (place.turn, 1, place.seq, 5.0)
    assert account.outstanding() == {} and k.g.bytes.total == 0
    k.hosts.said[API] = HostThrottle(version=2)
    k.g.look()
    assert (head.state, waits.state) == ("granted", "waiting") and account.outstanding() == {"bytes_in_flight": 1}
    for w in head, waits:
        k.g.withdraw(w)
    _nothing_left(k, account, other)


def test_a_replacement_that_had_a_place_of_its_own_keeps_the_better_of_the_two(kit):
    k = kit(1)
    a, account, want, ask = _run(k, "a")
    b, other, _, ask_b = _run(k, "b")
    busy, waits, old = ask_b("busy"), ask_b("b1"), ask("old")
    assert a.turn > b.turn
    new = k.g.replace(old, want("met a pause", place=Place(turn=0, seq=0, passed=5)))
    assert (a.turn, new.seq, new.passed) == (0, 0, 5)
    _end(k, busy)
    assert (new.state, waits.state) == ("granted", "waiting")
    for w in new, waits:
        k.g.withdraw(w)
    _nothing_left(k, account, other)


class Interrupt(BaseException):
    pass


@pytest.mark.parametrize("granted", [False, True], ids=["still waiting", "granted meanwhile"])
def test_an_interrupted_replacement_leaves_the_old_entry(kit, monkeypatch, granted):
    k = kit(1)
    a, account, want, ask = _run(k, "a")
    busy, old = ask("busy"), ask("old")
    real = k.g.look

    def look(host=None):
        if granted:
            _end(k, busy)
            real(host)
        raise Interrupt

    with monkeypatch.context() as m:
        m.setattr(k.g, "look", look)
        m.setattr(k.g, "_passes", k.g._passes)
        if granted:  # the place comes back, and goes to the new entry, before the interruption
            m.setattr(k.g, "look", lambda host=None: real(host))
            passes, once = k.g._passes, []

            def interrupted():
                passes()
                if not once and k.g.waiting() == ():
                    once.append(True)
                    raise Interrupt

            m.setattr(k.g, "_passes", interrupted)
            k.s._send_limit = 2
        with pytest.raises(Interrupt):
            k.g.replace(old, want("new"))
    assert k.g.waiting() in ((), ("old",)) and old.state in ("waiting", "granted")
    assert a.waiting == (old.state == "waiting") and k.s.count("send") == 1 + (old.state == "granted")
    for w in old, busy:
        k.g.withdraw(w)
    _nothing_left(k, account)


def test_a_place_that_comes_back_meanwhile_is_given_once_and_in_turn(kit):
    """A place given back on another thread, in every order with the
    replacement that a barrier and a short, varied delay bring about: one of
    the two is granted, never both, and never the other requester before it."""
    seen, chance = set(), random.Random(7)
    for i in range(300):
        k = kit(1)
        a, account, want, ask = _run(k, "a")
        b, other, _, ask_b = _run(k, "b")
        grant = k.g.take(ask_b("busy"))
        old, waits, start = ask("old"), ask_b("b1"), threading.Barrier(2)
        spin = chance.randrange(3000) if i % 2 else 0

        def give_back():
            start.wait(WAIT)
            for _ in range(3000 - spin if i % 2 else 0):
                pass
            grant.abandon()

        t = threading.Thread(target=give_back)
        t.start()
        start.wait(WAIT)
        for _ in range(spin):
            pass
        new = k.g.replace(old, want("new"))
        t.join(WAIT)
        states = old.state, new and new.state, waits.state
        assert states in (("withdrawn", "granted", "waiting"), ("granted", None, "waiting"))
        seen.add(states)
        for w in filter(None, (old, new, waits)):
            k.g.withdraw(w)
        _nothing_left(k, account, other)
    assert ("withdrawn", "granted", "waiting") in seen


def test_an_owners_head_takes_over_its_one_entry_and_the_other_goes_on_later(kit):
    """The same through a mailbox: at most one place is asked for, the head
    has it, and nobody else's request goes before it."""
    k = kit(3)
    k.hosts.said[API] = HostThrottle(limit=1)
    a, account, want, _ = _run(k, "a")
    _, other, _, ask_b = _run(k, "b")
    used = []
    with Mailbox(k.timers, None, "a run") as box:
        a.wake, box.requester, box.one_entry = box.wake, a, True
        busy = box.ask("busy", want("busy"), used.append)
        assert busy is not None and box.ask("behind", want("behind"), used.append) is None
        assert box.ask("another", want("another"), used.append) is None
        waits = ask_b("b1")
        assert k.g.waiting() == ("behind", "b1")
        assert [box.standing(x) for x in ("busy", "behind", "another")] == ["out", "asked", "put off"]
        k.hosts.said[API] = HostThrottle(limit=2)
        box.head = "head"
        head = box.ask("head", want("head"), used.append)
        assert head is not None and waits.state == "waiting" and not box.asks
        assert box.standing("behind") == "put off"
        head.abandon()
        assert waits.state == "granted"
        box.resume("behind")
        assert box.standing("behind") == "asked" and k.g.waiting() == ("behind",)
        k.g.withdraw(waits)
        assert box.next() == ("sent", "behind") and len(used) == 1  # used by what it was made for, and told
        used[0].abandon()
        busy.abandon()
        box.frozen = True
        box.resume("another")
        assert box.standing("another") == "put off" and box.busy
        box.forget("another")
        assert not box.busy
    _nothing_left(k, account, other)


def test_a_head_whose_entry_was_granted_that_moment_asks_after_it_is_used(kit):
    k = kit(1)
    a, account, want, _ = _run(k, "a")
    used = []
    with Mailbox(k.timers, None, "a run") as box:
        a.wake, box.requester, box.one_entry, box.head = box.wake, a, True, "head"
        busy = box.ask("busy", want("busy"), used.append)
        assert box.ask("behind", want("behind"), used.append) is None
        busy.abandon()  # the place goes to it, and its owner has not looked yet
        assert box.ask("head", want("head"), used.append) is None
        assert box.standing("head") == "put off" and k.s.count("send") == 1
        assert box.next() == ("sent", "behind") and len(used) == 1
        box.resume("head")
        assert k.g.waiting() == ("head",)
        used[0].abandon()
        assert box.next() == ("sent", "head")
        used[1].abandon()
    _nothing_left(k, account)
