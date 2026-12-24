"""One fair permit for the work that holds the interpreter: the queue, the
step, the cancel, what nests, and that nothing keeps it.

Interleavings are made with events and by looking at the queue, never with a
sleep; every wait has its own limit, and the periodic look is an hour away
except where it is what is tested."""

import threading

import pytest

from cendat.contracts import OperationCancelled
from cendat.engine import CancelToken
from cendat.engine import permit as P

from .catalog_support import until

WAIT = 15


@pytest.fixture(autouse=True)
def at_every_step(monkeypatch):
    monkeypatch.setattr(P, "SLICE", 0.0)
    monkeypatch.setattr(P, "NET", 3600.0)


class Worker(threading.Thread):
    """A thread whose exception, or value, the test reads."""

    def __init__(self, fn, *args):
        super().__init__(daemon=True)
        self.fn, self.args = fn, args
        self.value = self.error = None
        self.start()

    def run(self):
        try:
            self.value = self.fn(*self.args)
        except BaseException as exc:  # noqa: BLE001 - read by the test
            self.error = exc

    def done(self):
        self.join(WAIT)
        assert not self.is_alive(), "the thread did not end"
        return self


def free(permit):
    return permit._holder is None and not permit._queue


def queued(permit, n):
    assert until(lambda: permit.waiting == n), permit


# -- the queue -----------------------------------------------------------------


def test_the_permit_goes_to_the_longest_waiter():
    permit, order, workers = P.Permit(), [], []

    def work(name):
        with permit.turn():
            order.append(name)

    with permit.turn():
        for k, name in enumerate("abc"):
            workers.append(Worker(work, name))
            queued(permit, k + 1)
        assert order == []
    for w in workers:
        assert w.done().error is None
    assert order == ["a", "b", "c"] and free(permit)


def test_two_turns_alternate_by_step():
    permit, order = P.Permit(), []

    def work(name):
        with permit.turn():
            for _ in range(5):
                order.append(name)
                P.step()

    with permit.turn():
        a = Worker(work, "a")
        queued(permit, 1)
        b = Worker(work, "b")
        queued(permit, 2)
    a.done(), b.done()
    assert "".join(order) == "ab" * 5 and a.error is b.error is None


def test_between_an_entry_and_its_grant_every_other_turn_holds_once():
    permit, order, stop = P.Permit(), [], threading.Event()

    def work(name):
        with permit.turn() as turn:
            while not stop.is_set():
                order.append(name)
                turn.step()

    with permit.turn():
        others = [Worker(work, n) for n in "abc"]
        queued(permit, 3)
    assert until(lambda: len(order) > 30)
    before = []

    def late():
        with permit.turn():
            before.extend(order)
            stop.set()

    Worker(late).done()
    for w in others:
        assert w.done().error is None
    # In a run of turns no name comes again before the others have had theirs.
    assert all(len(set(before[k:k + 3])) == 3 for k in range(len(before) - 3))


def test_a_step_with_nobody_waiting_keeps_the_permit():
    permit = P.Permit()
    with permit.turn() as turn:
        grants = permit._grants
        for _ in range(10):
            turn.step()
        assert permit._grants == grants and P.held()
    assert free(permit) and not P.held()


def test_a_step_hands_over_only_once_the_slice_is_used(monkeypatch):
    monkeypatch.setattr(P, "SLICE", 3600.0)
    permit = P.Permit()
    with permit.turn() as turn:
        w = Worker(lambda: permit.turn().__enter__().__exit__())
        queued(permit, 1)
        turn.step()
        assert P.held() and permit.waiting == 1
        turn._since -= 3601.0
        turn.step()
        assert permit.waiting == 0 and w.done().error is None and P.held()
    assert free(permit)


def test_a_step_looks_at_the_queue_again_under_the_lock():
    """The last waiter left between the holder's look and its hand-over."""
    permit = P.Permit()
    with permit.turn() as turn:
        grants = permit._grants
        assert permit._hand_over(turn, None) is True
        assert permit._holder is turn and permit._grants == grants and not permit._queue


# -- a cancel ---------------------------------------------------------------------


@pytest.mark.parametrize("lent", [True, False])
def test_a_cancelled_waiter_leaves_and_the_next_is_served(lent):
    permit, token, ran = P.Permit(), CancelToken(), []

    def work(cancel, name):
        with permit.turn(cancel, lent=lent):
            ran.append((name, P.held()))
            P.step()

    with permit.turn():
        first = Worker(work, token, "first")
        queued(permit, 1)
        second = Worker(work, None, "second")
        queued(permit, 2)
        token.cancel()
        queued(permit, 1)
        first.done()
    second.done()
    assert second.error is None and ("second", True) in ran and free(permit)
    if not lent:
        assert first.error is None and ("first", False) in ran  # it went on without
    else:
        assert isinstance(first.error, OperationCancelled) and len(ran) == 1


def test_a_waiter_cancelled_at_a_step_raises_and_leaves_nothing():
    permit, token = P.Permit(), CancelToken()
    entered, go = threading.Event(), threading.Event()

    def work():
        with permit.turn(token, lent=True) as turn:
            entered.set()
            assert go.wait(WAIT)
            turn.step()

    w = Worker(work)
    assert entered.wait(WAIT)
    release = threading.Event()

    def hold():
        with permit.turn():
            assert release.wait(WAIT)

    h = Worker(hold)
    queued(permit, 1)
    go.set()
    assert until(lambda: permit._thread is h) and until(lambda: permit.waiting == 1)
    token.cancel()
    assert isinstance(w.done().error, OperationCancelled) and permit.waiting == 0
    release.set()
    assert h.done().error is None and free(permit)


@pytest.mark.parametrize("first", ["the grant", "the cancel"])
@pytest.mark.parametrize("lent", [True, False])
def test_a_grant_that_meets_a_cancel_is_passed_on_once(first, lent):
    """Both happened before the waiter ran: whichever came first, the permit
    goes on exactly once, to the next in the queue."""
    permit, holder = P.Permit(), P.Permit().turn()
    token = CancelToken()
    root = permit.turn(token, lent=lent)
    with permit._lock:
        permit._grant(holder, threading.current_thread())
        waiter = P._Waiter(root)
        after = P._Waiter(permit.turn())
        permit._queue.extend([waiter, after])
    if first == "the grant":
        permit._give(holder)
        token.cancel()
    else:
        token.cancel()
        permit._give(holder)
    grants = permit._grants
    assert permit._wait(waiter, token) is True  # a grant wins
    if not lent:
        root._got(True)
        assert permit._holder is root and not after.granted
        permit._give(root)
    else:
        with pytest.raises(OperationCancelled):
            root._got(True)
    assert after.granted and permit._holder is after.root and permit._grants == grants + 1


@pytest.mark.parametrize("granted", [False, True])
def test_an_exception_inside_the_wait_gives_the_permit_up_once(monkeypatch, granted):
    permit = P.Permit()

    class Interrupted(BaseException):
        pass

    class Wake(threading.Event):
        def wait(self, timeout=None):
            if getattr(self, "breaks", False):
                if granted:
                    permit._give(holder)
                raise Interrupted()
            return super().wait(timeout)

    monkeypatch.setattr(P.threading, "Event", Wake)
    holder, after = permit.turn(), P._Waiter(permit.turn())
    with permit._lock:
        permit._grant(holder, threading.current_thread())
    turn = permit.turn()
    real = P._Waiter

    def waiter(root):
        w = real(root)
        w.wake.breaks = True
        return w

    monkeypatch.setattr(P, "_Waiter", waiter)

    def enter():
        with turn:
            pytest.fail("it never held")

    if granted:
        # The next in the queue is served by the one that was interrupted.
        class Queue(type(permit._queue)):
            def append(self, item):
                super().append(item)
                super().append(after)

        permit._queue = Queue()
    with pytest.raises(Interrupted):
        enter()
    if granted:
        assert after.granted and permit._holder is after.root and not permit._queue
    else:
        assert permit._holder is holder and not permit._queue
    assert not P.held()


def test_a_lent_turn_looks_at_its_cancel_when_nobody_waits():
    permit, token = P.Permit(), CancelToken()
    with pytest.raises(OperationCancelled):
        with permit.turn(token, lent=True) as turn:
            turn.step()
            P.step()
            token.cancel()
            turn.step()
    assert free(permit)
    with pytest.raises(OperationCancelled):
        with permit.turn(token, lent=True):
            pytest.fail("it was cancelled before it began")
    assert free(permit) and not P.held()


def test_a_token_that_cannot_call_is_looked_at(monkeypatch):
    monkeypatch.setattr(P, "NET", 0.01)

    class Flag:
        cancelled = False

    permit, flag = P.Permit(), Flag()
    with permit.turn():
        w = Worker(lambda: permit.turn(flag, lent=True).__enter__())
        queued(permit, 1)
        flag.cancelled = True
        assert isinstance(w.done().error, OperationCancelled) and permit.waiting == 0


# -- raising, dying ------------------------------------------------------------------


def test_a_holder_that_raises_gives_it_back():
    permit = P.Permit()
    with pytest.raises(KeyError):
        with permit.turn():
            raise KeyError("work")
    assert free(permit) and not P.held()


def test_a_holder_whose_thread_ended_gives_it_back(monkeypatch):
    monkeypatch.setattr(P, "NET", 0.01)
    permit, kept = P.Permit(), []

    def work():
        with permit.turn():
            yield

    def leave_it():
        kept.append(work())
        next(kept[0])

    Worker(leave_it).done()
    assert permit._holder is not None
    with permit.turn():
        holder = permit._holder
        kept.pop().close()  # its block ends here, on another thread, and gives nothing it does not hold
        assert permit._holder is holder and P.held()
    assert free(permit)


def test_only_the_very_hold_that_was_looked_at_is_ended():
    """Whether the holder's thread lives is asked outside the lock: a grant
    made meanwhile stands."""
    permit = P.Permit()
    dead, new = permit.turn(), permit.turn()

    class Thread:
        def is_alive(self):
            assert not permit._lock.locked(), "asked under the lock"
            with permit._lock:
                permit._grant(new, threading.current_thread())
            return False

    waiter = P._Waiter(permit.turn())
    with permit._lock:
        permit._grant(dead, Thread())
        permit._queue.append(waiter)
    permit._look_at_the_holder()
    assert permit._holder is new and not waiter.granted
    # The same turn, holding again since, is another hold.
    class Again(Thread):
        def is_alive(self):
            with permit._lock:
                permit._grant(dead, threading.current_thread())
            return False

    with permit._lock:
        permit._grant(dead, Again())
    permit._look_at_the_holder()
    assert permit._holder is dead and not waiter.granted


# -- nesting and aside ------------------------------------------------------------------


def test_two_engines_turns_nest_and_a_thread_never_holds_two():
    a, b = P.Permit(), P.Permit()
    with a.turn() as outer:
        assert a._holder is outer
        with b.turn() as inner:
            assert free(a) and b._holder is inner and P.held()
            with a.turn() as again:
                assert free(b) and a._holder is again and again is not outer
                again.step()
            assert free(a) and b._holder is inner
            inner.step()
        assert free(b) and a._holder is outer and P.held()
        outer.step()
    assert free(a) and free(b) and not P.held()


def test_a_turn_of_the_same_permit_joins():
    permit = P.Permit()
    with permit.turn() as outer:
        grants = permit._grants
        with permit.turn(lent=True) as inner:
            assert permit._holder is outer and permit._grants == grants
            inner.step()
            with pytest.raises(RuntimeError):
                outer.step()  # the inner one is current
        assert permit._holder is outer and P.held()
    assert free(permit)


def test_the_cancel_of_an_inner_turn_ends_its_wait_and_not_the_outer_turn():
    permit, token, caught = P.Permit(), CancelToken(), []
    inside, go = threading.Event(), threading.Event()

    def work():
        with permit.turn() as outer:
            try:
                with permit.turn(token, lent=True) as inner:
                    inside.set()
                    assert go.wait(WAIT)
                    inner.step()
            except OperationCancelled:
                caught.append(P.held())
            outer.step()  # it queues again
            caught.append(P.held())

    w = Worker(work)
    assert inside.wait(WAIT)
    release = threading.Event()

    def hold():
        with permit.turn():
            assert release.wait(WAIT)

    h = Worker(hold)
    queued(permit, 1)
    go.set()
    assert until(lambda: permit._thread is h) and until(lambda: permit.waiting == 1)
    token.cancel()
    assert until(lambda: caught == [False]) and until(lambda: permit.waiting == 1)
    release.set()
    assert w.done().error is None and h.done().error is None
    assert caught == [False, True] and free(permit)


def test_aside_gives_the_permit_and_takes_it_back_in_turn():
    permit = P.Permit()
    with permit.turn() as turn:
        with turn.aside():
            assert free(permit) and not P.held()
            P.step()  # nothing to step
            Worker(lambda: permit.turn().__enter__().__exit__()).done()
            with pytest.raises(RuntimeError):
                turn.step()
        assert permit._holder is turn and P.held()
        with P.aside():
            assert free(permit)
            with permit.turn():
                assert P.held()
        assert permit._holder is turn
    assert free(permit)
    with P.aside():
        pass


def test_leaving_aside_never_raises_a_cancel_and_the_next_step_does():
    permit, token = P.Permit(), CancelToken()
    seen = []

    def work():
        with permit.turn(token, lent=True) as turn:
            with pytest.raises(KeyError):
                with turn.aside():
                    token.cancel()
                    raise KeyError("the first exception")
            seen.append(P.held())
            turn.step()

    assert isinstance(Worker(work).done().error, OperationCancelled)
    assert seen == [False] and free(permit)


def test_a_lazy_aside_never_waits_and_the_next_step_does():
    permit = P.Permit()
    release, holding = threading.Event(), threading.Event()

    def hold():
        with permit.turn():
            holding.set()
            assert release.wait(WAIT)

    with permit.turn() as turn:
        with P.aside(lazy=True):
            h = Worker(hold)
            assert holding.wait(WAIT)
        assert not P.held() and permit.waiting == 0  # back at once, without
        threading.Thread(target=lambda: until(lambda: permit.waiting == 1) and release.set(), daemon=True).start()
        turn.step()
        assert P.held()
    assert h.done().error is None and free(permit)


def test_a_turn_belongs_to_its_thread_and_is_entered_once():
    permit = P.Permit()
    with permit.turn() as turn:
        assert isinstance(Worker(turn.step).done().error, RuntimeError)
        assert isinstance(Worker(turn.aside).done().error, RuntimeError)
        assert Worker(P.held).done().value is False
    for use in (turn.step, turn.aside, turn.__enter__):
        with pytest.raises(RuntimeError):
            use()
    assert free(permit)


def test_a_crossing_is_refused_only_while_holding_and_only_when_checked(monkeypatch):
    permit = P.Permit()
    crossing = getattr(P.crossing, "__wrapped__", P.crossing)  # not counted against this test
    monkeypatch.setattr(P, "CHECKED", True)
    crossing("nothing held")
    with permit.turn() as turn:
        with pytest.raises(AssertionError, match="across a file"):
            crossing("a file")
        with turn.aside():
            crossing("a file")
        monkeypatch.setattr(P, "CHECKED", False)
        crossing("a file")


def test_one_permit_for_everything_on_one_queue_of_waits():
    from cendat.engine.clock import VirtualClock
    from cendat.engine.supervisor import Supervisor

    clock, one, two = VirtualClock(), Supervisor(1), Supervisor(1)
    assert P.permit_of(one.timers(clock)) is P.permit_of(one.timers(clock))
    assert P.permit_of(one.timers(clock)) is not P.permit_of(two.timers(clock))
    token = CancelToken()
    given = P.decoding(one.timers(clock), token)
    assert given.arrived() is True
    with given.turn():
        assert P.permit_of(one.timers(clock))._holder is not None
    token.cancel()
    assert given.arrived() is False


def test_many_threads_never_hold_at_once():
    permit, inside, worst, turns = P.Permit(), [], [], [0] * 6

    def work(k):
        with permit.turn() as turn:
            for n in range(60):
                inside.append(k)
                worst.append(len(inside))
                turns[k] += 1
                inside.remove(k)
                if n % 7 == 3:
                    with turn.aside():
                        pass
                turn.step()

    workers = [Worker(work, k) for k in range(6)]
    assert all(w.done().error is None for w in workers)
    assert max(worst) == 1 and turns == [60] * 6 and free(permit)
