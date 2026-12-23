"""The metadata catalog's shared fetches: one fetch per endpoint per
generation, carried on a thread of its own and registered on the
supervisor; a caller's cancel ends only its own wait; close() reports and
stops a fetch; a fetch across a refresh fills only its own generation.

Order is fixed with gates and by waiting for the catalog's own account of
who waits (``pending()``); every wait is bounded."""

import gc
import threading

import pytest

from cendat.contracts import MetadataUnavailableError, OperationCancelled, RunStateError
from cendat.engine import CancelToken
from cendat.engine.clock import Clock
from cendat.engine.supervisor import Supervisor
from cendat.testing.catalog_kit import status
from cendat.testing.world import ACS5_2023, COUNTY

from .catalog_support import WAIT, Caller, catalog, path_of, until, waiters

VARIABLES = path_of(ACS5_2023, "variables.json")
NAME = "cendat-fetch-variables-acs/acs5@2023-g1"
#: The register name of the fetch's first send, which holds a place under
#: the supervisor's limit on sends while it is on the wire.
SEND = "cendat-send-fetch-variables-acs/acs5@2023-g1-1"
HTTP = pytest.mark.parametrize("http", [False, True], ids=["fake", "http"])


def _no_activity(cat) -> bool:
    return cat.supervisor.wait_until(lambda state, acts: not acts, WAIT)


def _ready(cat) -> None:
    """Read the product list, and wait until its fetch has ended (it wakes
    its callers just before its activity ends)."""
    cat.products()
    assert _no_activity(cat)


@HTTP
def test_twenty_callers_at_once_share_one_request(http):
    cat, service, _ = catalog(http=http)
    _ready(cat)
    gate = service.hold(VARIABLES)
    callers = [Caller(cat.variables, ACS5_2023) for _ in range(20)]
    for c in callers:
        c.start()
    try:
        assert gate.wait_entered(WAIT)
        # Every caller waits on the one fetch; a second request ends the wait at once.
        assert until(lambda: waiters(cat, "variables") == 20 or service.count(VARIABLES) > 1)
        assert service.count(VARIABLES) == 1
        assert waiters(cat, "variables") == 20 and cat.supervisor.names() == (NAME, SEND)
    finally:
        gate.release()  # also when an assertion fails, so that no held fetch outlives the test
    results = [c.outcome() for c in callers]
    assert all(error is None for _, error in results)
    first = results[0][0]
    assert all(value is first for value, _ in results) and len(first) == 78
    assert service.count(VARIABLES) == 1
    assert _no_activity(cat)
    assert cat.variables(ACS5_2023) is first and service.count(VARIABLES) == 1


def test_the_fetch_runs_on_a_thread_of_its_own_registered_on_the_supervisor():
    supervisor = Supervisor(4)
    cat, service, _ = catalog(supervisor=supervisor)
    _ready(cat)
    gate = service.hold(VARIABLES)
    caller = Caller(cat.variables, ACS5_2023)
    caller.start()
    assert gate.wait_entered(WAIT)
    activity, send = supervisor.snapshot()
    assert activity.kind == "fetch" and activity.name == NAME and activity.state == "running"
    assert activity.thread is not caller and activity.thread.name == NAME
    # Its send holds a place under the limit on sends, on the fetch's thread.
    assert send.kind == "send" and send.name == SEND and send.thread is activity.thread and supervisor.count("send") == 1
    gate.release()
    assert caller.outcome()[1] is None
    assert supervisor.wait_until(lambda state, acts: not acts, WAIT)


def test_a_caller_that_cancels_returns_promptly_while_the_fetch_completes_for_another_and_is_kept():
    cat, service, _ = catalog()
    _ready(cat)
    gate = service.hold(VARIABLES)
    service.script(VARIABLES, status(503))  # the fetch has a retry to make after the cancel
    token = CancelToken()
    leaving = Caller(cat.variables, ACS5_2023, cancel=token)
    staying = Caller(cat.variables, ACS5_2023)
    leaving.start()
    staying.start()
    assert gate.wait_entered(WAIT) and until(lambda: waiters(cat, "variables") == 2)
    token.cancel()
    value, error = leaving.outcome(timeout=2.0)
    assert isinstance(error, OperationCancelled) and value is None
    assert cat.supervisor.names() == (NAME, SEND)  # the fetch goes on
    gate.release()
    value, error = staying.outcome()
    assert error is None and len(value) == 78
    assert cat.variables(ACS5_2023) is value and service.count(VARIABLES) == 2


def test_when_every_caller_has_gone_the_fetch_still_completes_and_its_answer_is_kept():
    cat, service, _ = catalog()
    _ready(cat)
    gate = service.hold(VARIABLES)
    service.script(VARIABLES, status(503))
    tokens = [CancelToken(), CancelToken()]
    callers = [Caller(cat.variables, ACS5_2023, cancel=t) for t in tokens]
    for c in callers:
        c.start()
    assert gate.wait_entered(WAIT) and until(lambda: waiters(cat, "variables") == 2)
    for t in tokens:
        t.cancel()
    assert all(isinstance(c.outcome(timeout=2.0)[1], OperationCancelled) for c in callers)
    assert cat.pending() == ((NAME, 0),)
    gate.release()
    assert _no_activity(cat)
    assert len(cat.variables(ACS5_2023)) == 78 and service.count(VARIABLES) == 2


def test_a_caller_cancelled_before_it_asks_sends_nothing():
    cat, service, _ = catalog()
    token = CancelToken()
    token.cancel()
    with pytest.raises(OperationCancelled):
        cat.variables(ACS5_2023, cancel=token)
    assert service.count() == 0


class _HeldClock(Clock):
    """A clock that stands still, so a retry wait ends only when its token is
    cancelled; it says (``sleeping``) when one is asked of it."""

    def __init__(self):
        self.sleeping = threading.Event()

    def monotonic(self):
        return 0.0

    def asked(self, seconds, cancel=None):
        self.sleeping.set()


def test_close_during_a_fetch_reports_it_by_name_and_the_fetch_makes_no_further_send():
    supervisor = Supervisor(4)
    clock = _HeldClock()
    cat, service, _ = catalog(supervisor=supervisor, clock=clock, retries=3)
    _ready(cat)
    service.script(VARIABLES, status(503))
    caller = Caller(cat.variables, ACS5_2023)
    caller.start()
    assert clock.sleeping.wait(WAIT)  # the fetch is waiting to try again
    tokens = supervisor.begin_close()
    left = supervisor.wait_empty(lambda: 0.0)
    assert NAME in left and set(left) <= {NAME, "cendat-timer"}  # the timer may still be ending
    for token in tokens:
        token.cancel()
    assert supervisor.wait_until(lambda state, acts: state == "closed" and not acts, WAIT)
    value, error = caller.outcome()
    assert isinstance(error, OperationCancelled)
    assert service.count(VARIABLES) == 1
    with pytest.raises(RunStateError):
        cat.levels(ACS5_2023)


def test_close_during_a_send_on_the_wire_waits_for_the_send_and_then_the_fetch_ends():
    cat, service, _ = catalog()  # its own register
    _ready(cat)
    gate = service.hold(VARIABLES)
    caller = Caller(cat.variables, ACS5_2023)
    caller.start()
    assert gate.wait_entered(WAIT)
    assert cat.close(timeout=0.05) == (NAME, SEND)  # the send is on the wire: a cancel does not interrupt it
    gate.release()
    assert _no_activity(cat)
    assert cat.close(timeout=0.05) == () and cat.supervisor.state == "closed"
    caller.outcome()
    assert service.count(VARIABLES) == 1


def test_a_fetch_held_across_a_refresh_does_not_fill_the_new_generation():
    cat, service, _ = catalog()
    _ready(cat)
    pinned = cat.snapshot()
    gate = service.hold(VARIABLES)
    old = Caller(cat.variables, ACS5_2023)
    old.start()
    assert gate.wait_entered(WAIT)
    assert cat.refresh() == 2
    gate.release()
    value, error = old.outcome()
    assert error is None and len(value) == 78
    assert _no_activity(cat)
    # The pinned reader reads the old generation, which the fetch filled.
    assert pinned.variables(ACS5_2023) is value and service.count(VARIABLES) == 1
    # The new generation was not filled by it: it reads again.
    fresh = cat.variables(ACS5_2023)
    assert fresh is not value and fresh == value
    assert service.count(VARIABLES) == 2 and service.count("/data.json") == 2


def test_callers_of_two_generations_do_not_share_a_fetch():
    cat, service, _ = catalog()
    _ready(cat)
    gate = service.hold(VARIABLES)
    old = Caller(cat.variables, ACS5_2023)
    old.start()
    assert gate.wait_entered(WAIT)
    cat.refresh()
    cat.products()  # the old fetch is still held: its activity stays
    new = Caller(cat.variables, ACS5_2023)
    new.start()
    assert until(lambda: service.count(VARIABLES) == 2)
    assert sorted(name for name, _ in cat.pending()) == [NAME, NAME[:-1] + "2"]
    gate.release()
    assert old.outcome()[1] is None and new.outcome()[1] is None
    assert old.value is not new.value


def test_a_transient_failure_reaches_every_waiter_and_is_not_remembered():
    cat, service, _ = catalog(retries=0)
    _ready(cat)
    gate = service.hold(VARIABLES)
    service.script(VARIABLES, status(503))
    callers = [Caller(cat.variables, ACS5_2023) for _ in range(5)]
    for c in callers:
        c.start()
    assert gate.wait_entered(WAIT) and until(lambda: waiters(cat, "variables") == 5)
    gate.release()
    errors = [c.outcome()[1] for c in callers]
    assert all(isinstance(e, MetadataUnavailableError) and e.retryable for e in errors)
    assert len({id(e) for e in errors}) == 5  # each waiter raises its own
    assert service.count(VARIABLES) == 1
    assert _no_activity(cat)
    assert len(cat.variables(ACS5_2023)) == 78 and service.count(VARIABLES) == 2


def test_many_callers_of_many_endpoints_at_once_send_each_request_once():
    cat, service, _ = catalog()
    _ready(cat)
    barrier = threading.Barrier(24, timeout=WAIT)

    def call(i):
        barrier.wait()
        kind = i % 4
        if kind == 0:
            return cat.variables(ACS5_2023)
        if kind == 1:
            return cat.groups(ACS5_2023)
        if kind == 2:
            return cat.levels(ACS5_2023)
        return cat.codes(ACS5_2023, COUNTY, within={"state": "44"})

    callers = [Caller(call, i) for i in range(24)]
    for c in callers:
        c.start()
    assert all(c.outcome()[1] is None for c in callers)
    paths = [p for p, _ in service.requests()]
    assert sorted(paths) == sorted(set(paths)) and len(paths) == 6  # data.json, 4 documents, 1 listing
    assert _no_activity(cat)


def test_an_old_generation_is_let_go_once_nothing_holds_it():
    cat, _, _ = catalog()
    snap = cat.snapshot()
    snap.variables(ACS5_2023)
    cat.refresh()
    assert cat.snapshot(1).generation == 1
    del snap
    gc.collect()
    with pytest.raises(MetadataUnavailableError):
        cat.snapshot(1)
