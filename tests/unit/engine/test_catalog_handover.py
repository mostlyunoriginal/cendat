"""Handing a shared metadata fetch to its thread: whatever fails or
interrupts between registering the fetch and its thread taking it over, the
fetch ends for its waiters (the library's error, never a hang), leaves the
fetches in flight and the register, and the next caller starts a new one;
once the thread has taken it over, the thread ends it.

Order is fixed with the supervisor's own account (``wait_until``), gates
the test kit notifies, and bounded waits; nothing rests on a sleep."""

import threading

import pytest

from cendat.contracts import MetadataUnavailableError
from cendat.engine.supervisor import Supervisor
from cendat.testing.world import ACS5_2023

from .catalog_support import WAIT, catalog, path_of

VARIABLES = path_of(ACS5_2023, "variables.json")


class Interrupt(BaseException):
    """Stands for an interruption (``KeyboardInterrupt`` and the like)."""


def _ready(cat):
    cat.products()
    assert cat.supervisor.wait_until(lambda state, acts: not acts, WAIT)


def _failing_fetch_thread(monkeypatch, at, *, after=None):
    """The next fetch thread fails once: at construction, at start, or with
    an interruption during start, before it runs or once ``after()``
    holds."""
    real_thread = threading.Thread
    once = [1]

    class Failing(real_thread):
        def __init__(self, *a, **kw):
            if at == "construction" and str(kw.get("name", "")).startswith("cendat-fetch-") and once:
                once.pop()
                raise RuntimeError("can't make a thread")
            super().__init__(*a, **kw)

        def start(self):
            if at == "construction" or not self.name.startswith("cendat-fetch-") or not once:
                return super().start()
            once.pop()
            if at == "start":
                raise RuntimeError("can't start new thread")
            if at == "interrupted-before":
                raise Interrupt()
            super().start()
            assert after(), "the fetch's thread never took it over"
            raise Interrupt()

    monkeypatch.setattr(threading, "Thread", Failing)
    return once, real_thread


@pytest.mark.parametrize("at", ["construction", "start", "interrupted-before"])
def test_a_fetch_whose_thread_cannot_take_it_over_ends_for_its_waiters_and_the_next_caller_starts_anew(
        monkeypatch, at):
    supervisor = Supervisor(4)
    cat, service, _ = catalog(supervisor=supervisor)
    _ready(cat)
    once, real_thread = _failing_fetch_thread(monkeypatch, at)
    if at == "interrupted-before":
        with pytest.raises(Interrupt):
            cat.variables(ACS5_2023)
    else:
        with pytest.raises(MetadataUnavailableError) as info:
            cat.variables(ACS5_2023)
        assert info.value.issues[0].retryable
    assert not once  # the failure was met
    # Nothing is left in flight or registered, and nothing was sent.
    assert cat.pending() == () and supervisor.snapshot() == ()
    assert service.count(VARIABLES) == 0
    monkeypatch.setattr(threading, "Thread", real_thread)
    # The next caller starts a new fetch, which answers.
    assert len(cat.variables(ACS5_2023)) == 78 and service.count(VARIABLES) == 1
    assert supervisor.wait_until(lambda state, acts: not acts, WAIT)


def test_a_fetch_whose_start_is_interrupted_after_its_thread_took_it_is_ended_by_its_thread(monkeypatch):
    supervisor = Supervisor(4)
    cat, service, _ = catalog(supervisor=supervisor)
    _ready(cat)
    gate = service.hold(VARIABLES)

    def taken():
        # The request reaching the service is something the test can observe
        # (the gate notifies it), and only a thread that has taken the fetch
        # over sends it.
        return gate.wait_entered(WAIT)

    once, real_thread = _failing_fetch_thread(monkeypatch, "interrupted-after", after=taken)
    try:
        with pytest.raises(Interrupt):
            cat.variables(ACS5_2023)
        assert not once
        # The fetch goes on, on its own thread, still registered and in flight,
        # its send holding a place on the wire.
        assert [a.kind for a in supervisor.snapshot()] == ["fetch", "send"] and len(cat.pending()) == 1
    finally:
        gate.release()
    assert supervisor.wait_until(lambda state, acts: not acts, WAIT) and cat.pending() == ()
    monkeypatch.setattr(threading, "Thread", real_thread)
    # Its answer was kept: the next caller is answered without a new request.
    assert len(cat.variables(ACS5_2023)) == 78 and service.count(VARIABLES) == 1


@pytest.mark.parametrize("interrupted", [False, True], ids=["start-failed", "start-interrupted"])
def test_close_names_only_fetch_threads_that_might_still_return(key, monkeypatch, interrupted):
    from cendat.testing import ReferenceEngine, Scenario, county_case

    # Simulate an OS start that was accepted, but whose bootstrap (including
    # is_alive() becoming true) has not yet run when start is interrupted.
    original = threading.Thread
    fetches = []

    class FetchThread(original):
        def start(self):
            if not self.name.startswith("cendat-fetch-"):
                return super().start()
            fetches.append(self)
            if not interrupted:
                raise RuntimeError("no thread")
            raise Interrupt()

    with ReferenceEngine(Scenario(county_case({"10": ["001"]})), key) as engine:
        cat, service, _ = catalog(supervisor=engine.supervisor)
        _ready(cat)
        monkeypatch.setattr(threading, "Thread", FetchThread)
        try:
            with pytest.raises(Interrupt if interrupted else MetadataUnavailableError):
                cat.variables(ACS5_2023)
            (fetch,) = fetches
            assert not cat.pending() and not engine.supervisor.snapshot()
            remaining = engine.close(0.05)
            if interrupted:
                assert fetch.name in remaining and engine.supervisor.state == "closing"
            else:
                assert remaining == () and not engine.supervisor.lives()
        finally:
            if interrupted and fetches:
                original.start(fetches[0])
                fetches[0].join(WAIT)
        assert engine.close(WAIT) == () and not engine.supervisor.lives()
        assert service.count(VARIABLES) == 0

@pytest.mark.parametrize("interrupted", [True, False])
def test_standalone_catalog_close_tracks_fetch_through_bootstrap(monkeypatch, interrupted):
    cat, service, _ = catalog()
    _ready(cat)
    for life in cat.supervisor.lives():
        life.join(WAIT)
    original = threading.Thread
    pending = []

    class Fetch(original):
        def start(self):
            pending.append(self)
            if interrupted:
                raise Interrupt()
            raise RuntimeError("could not start")

    monkeypatch.setattr(threading, "Thread", Fetch)
    try:
        with pytest.raises(Interrupt if interrupted else MetadataUnavailableError):
            cat.variables(ACS5_2023)
        (thread,) = pending
        assert cat.close(0) == ((thread.name,) if interrupted else ())
        assert cat.supervisor.state == ("closing" if interrupted else "closed")
    finally:
        if interrupted and pending:
            original.start(pending[0])
            pending[0].join(WAIT)
    assert cat.close(WAIT) == () and cat.supervisor.state == "closed"
    assert service.count(VARIABLES) == 0


def test_catalog_with_a_shared_supervisor_leaves_shutdown_to_the_engine():
    supervisor = Supervisor(1)
    cat, _, _ = catalog(supervisor=supervisor)
    assert cat.close(0) == () and supervisor.state == "open"
    _ready(cat)
    assert cat.close(WAIT) == () and supervisor.state == "open"
