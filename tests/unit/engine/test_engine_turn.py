"""The permit lent to a front end: ``Engine.turn``, from any thread, and what
a caller that is inside one may ask of the engine."""

import dataclasses
import inspect
import threading
import time

import pytest

from cendat.contracts import EngineSettings, OperationCancelled, RunSettings
from cendat.engine import CancelToken, Credential, Engine, create_engine, load_result
from cendat.engine import permit as P
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY, FakeCensusAPI, Gate, ReferenceEngine, Retryable, Scenario, Stall, World, county_case
from cendat.testing.http import HttpFakeTransport
from cendat.testing.world import case_query

from .catalog_support import until
from .test_arrival import Caller

WAIT = 15
CASE = {"10": ["001", "003"]}


@pytest.fixture(autouse=True)
def at_every_step(monkeypatch):
    monkeypatch.setattr(P, "SLICE", 0.0)


class Gated(HttpFakeTransport):
    """The services over HTTP, each send decoding under the engine's permit,
    the catalog's too (as it would if it asked for it)."""

    engine = None

    def send(self, request, context):
        if context.decoding is None:
            context = dataclasses.replace(context, decoding=P.decoding(self.engine._timers, context.cancel))
        return super().send(request, context)


@pytest.fixture
def production():
    made = []

    def build(**settings):
        clock = VirtualClock()
        world = World()
        transport = Gated(FakeCensusAPI(world), clock=clock)
        engine = create_engine(Credential(TEST_KEY), settings=EngineSettings(**settings), transport=transport, clock=clock)
        transport.engine = engine
        made.append(engine)
        return engine

    yield build
    for e in made:
        assert e.close(WAIT) == ()
        e.transport.close()


@pytest.fixture
def query():
    return case_query("counties")


def permit(engine):
    return P.permit_of(engine._timers)


def free(engine):
    return permit(engine)._holder is None and permit(engine).waiting == 0


def test_the_method_is_part_of_the_interface():
    assert "turn" in Engine.__abstractmethods__
    assert list(inspect.signature(Engine.turn).parameters) == ["self", "cancel"]


def test_a_turn_from_threads_that_are_not_the_engines(query):
    order = []
    with ReferenceEngine(Scenario(county_case(CASE)), Credential(TEST_KEY)) as engine:
        def work(name):
            with engine.turn() as turn:
                for _ in range(3):
                    order.append(name)
                    turn.step()

        with engine.turn():
            workers = []
            for k, name in enumerate("ab"):
                workers.append(Caller(lambda name=name: work(name)))
                assert until(lambda: permit(engine).waiting == k + 1)
        for w in workers:
            w.result()
        assert "".join(order) == "ababab" and free(engine)
    with engine.turn() as turn:  # after close, for a result that outlives it
        turn.step()


def test_a_lent_turn_is_cancelled_like_any_wait(query):
    token = CancelToken()
    with ReferenceEngine(Scenario(county_case(CASE)), Credential(TEST_KEY)) as engine:
        def work():
            with engine.turn(cancel=token):
                pytest.fail("it was cancelled in the queue")

        with engine.turn():
            waiting = Caller(work)
            assert until(lambda: permit(engine).waiting == 1)
            token.cancel()
            with pytest.raises(OperationCancelled):
                waiting.result()
        assert free(engine)


def test_the_engines_long_calls_step_the_turn_of_their_caller(tmp_path):
    case = county_case({"10": [f"{k:03d}" for k in range(1, 900)]})
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY)) as engine:
        result = engine.start(case.query).result(WAIT)
        view = result.view()
        for work in (lambda: view.order([view.columns[5].name]), lambda: result.save(tmp_path / "saved"),
                     lambda: load_result(tmp_path / "saved").close()):
            stop = threading.Event()

            def other():
                n = 0
                while not stop.is_set():
                    with engine.turn():
                        n += 1
                return n

            beside = Caller(other)
            try:
                with engine.turn():
                    assert until(lambda: permit(engine).waiting == 1)
                    before = permit(engine)._grants
                    work()
                    # One waited: the first step gave it the permit, and it came back.
                    assert permit(engine)._grants >= before + 2, "it handed over at no step"
                    assert P.held()
            finally:
                stop.set()
            assert beside.result() >= 1
        assert free(engine)
        result.close()


# -- calls of the engine made inside a turn ---------------------------------------


@pytest.mark.parametrize("call", ["plan", "check"])
def test_a_preview_inside_a_turn_reads_cold_metadata(production, query, call):
    engine = production()
    with engine.turn() as turn:
        made = engine.plan(query) if call == "plan" else engine.check(query)
        assert not P.held(), "taken back at the next step, not before"
        turn.step()
        assert P.held()
    assert (made.work if call == "plan" else made == ()) and free(engine)


def test_a_preview_inside_a_turn_when_every_place_to_send_is_taken(production, query):
    """The one place is held by a run's send, which waits for the permit the
    caller holds."""
    engine = production(max_in_flight=1)
    plan = engine.plan(query)
    engine.catalog.refresh()
    with engine.turn() as turn:
        run = Caller(lambda: engine.start(plan)).result()  # not from here: it would put this turn aside
        assert until(lambda: permit(engine).waiting == 1 and engine.sends_in_flight == 1), permit(engine)
        assert engine.plan(query).digest()
        turn.step()
        assert run.result(WAIT).complete
    assert free(engine)


@pytest.mark.parametrize("call", ["wait", "result", "plan", "close"])
def test_a_time_limit_holds_behind_a_busy_holder(call):
    """The call returns in its own time without the permit, which another
    thread holds and does not give."""
    gate = Gate()
    case = county_case(CASE).on("metadata" if call == "plan" else "data", Stall(gate))
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    release, holding = threading.Event(), threading.Event()

    def hold():
        with engine.turn():
            holding.set()
            assert release.wait(WAIT)

    try:
        run = engine.start(case.query)
        assert until(lambda: engine.sends_in_flight == 1)
        with engine.turn() as turn:
            busy = Caller(hold)
            assert until(lambda: permit(engine).waiting == 1)
            began = time.monotonic()
            if call == "wait":
                assert run.wait(0.05) is False
            elif call == "close":
                engine.close(0.05)
            else:
                with pytest.raises(TimeoutError):
                    getattr(run, call)(0.05)
            assert holding.wait(WAIT) and not P.held()
            assert time.monotonic() - began < WAIT / 2, "it waited for the permit"
            release.set()
            turn.step()
            assert P.held()
        busy.result()
    finally:
        release.set()
        gate.release()
        assert engine.close(WAIT) == () and free(engine)


def test_time_neither_jumps_nor_hangs_behind_a_lent_turn(production, query):
    """Another engine on the same clock waits to try again: while a send
    waits here for the permit, that time does not come."""
    engine = production()
    case = county_case(CASE).on("data", Retryable("server_error", retry_after=2.0))
    other = ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=engine.clock)
    try:
        plan = engine.plan(query)
        with engine.turn() as turn:
            # Started from threads of their own: any engine's call would put
            # this thread's turn aside.
            run = Caller(lambda: engine.start(plan)).result()
            assert until(lambda: permit(engine).waiting == 1)
            beside = Caller(lambda: other.start(case.query, settings=RunSettings(retries=1))).result()
            assert until(lambda: any(e.item is not None and not e.after for e in other._timers.entries())), engine.clock.held_back()
            began = engine.clock.monotonic()
            assert not engine.clock.settled(0.1), "nothing held time back"
            assert engine.clock.monotonic() == began and not beside.state.terminal
            turn.step()
            assert run.result(WAIT).complete
        assert beside.result(WAIT).complete
        assert engine.clock.monotonic() == began + 2.0
    finally:
        assert other.close(WAIT) == ()
