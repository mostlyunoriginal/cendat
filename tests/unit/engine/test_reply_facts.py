"""What a reply counts for, and what is recorded of it.

A body that is alive counts among the engine's bytes until nobody holds it: so
what is handed to the owner of a request is what the check made and the
reply's plain facts, never a body nobody counts. And the moment a reply is held
to is the moment its body had been read, whatever comes after it."""

import threading

import pytest

from cendat.contracts import Reply, RunSettings, RunState
from cendat.contracts import transport as contract
from cendat.engine import Credential, create_engine
from cendat.engine import attempts as A
from cendat.engine import http as H
from cendat.engine import inflight as I
from cendat.engine import permit as P
from cendat.engine import scheduler as S
from cendat.engine.budget import Account
from cendat.engine.clock import VirtualClock
from cendat.engine.supervisor import Supervisor
from cendat.testing import (
    TEST_KEY,
    FakeCensusAPI,
    HttpResponse,
    ReferenceEngine,
    Rows,
    Scenario,
    World,
    county_case,
    tract_case,
)
from cendat.testing.http import http_transport
from cendat.testing.world import case_query

from .arrivals import reads_whole
from .catalog_support import Caller, until
from .test_arrival import BODY, DEADLINE, Bench, over_http

WAIT = 15


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    monkeypatch.setattr(I, "_RECHECK", 3600.0)


@pytest.fixture
def bench():
    made = []

    def build(transport, clock):
        made.append(Bench(transport, clock))
        return made[-1]

    yield build
    for b in made:
        b.close()
        close = getattr(b.transport, "close", None)
        if close is not None:
            close()


def world_engine(clock=None):
    clock = clock or VirtualClock()
    transport, _ = http_transport(FakeCensusAPI(World()), clock=clock)
    return create_engine(Credential(TEST_KEY), clock=clock, transport=transport)


def scripted(case):
    return ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=VirtualClock())


# --------------------------------------------------------------------------
# Every body that is alive is counted
# --------------------------------------------------------------------------


def _missing_a_column():
    case = county_case({"10": ["001"]})
    case.on("data", Rows(("NAME", "state"), tuple(("a name", "10") for _ in range(20))))
    return case


@pytest.mark.parametrize("kind", ["a listing", "a scripted listing", "a reply its check refuses", "a reply its check passes"])
def test_the_engine_counts_every_body_alive_when_an_owner_comes_to_settle(monkeypatch, kind):
    if kind == "a scripted listing":
        case = tract_case(counties={f"{n:03}": 1 for n in range(1, 201)})
        engine, query, asked = scripted(case), case.query, "lookup"
    elif kind == "a reply its check refuses":
        case = _missing_a_column()
        engine, query, asked = scripted(case), case.query, "data"
    else:
        engine, query, asked = world_engine(), case_query("tracts"), "lookup" if kind == "a listing" else "data"
        reads_whole(engine.transport)  # a reply read as it arrives has no body to keep
    settle, seen, go, there = A.settle, [], threading.Event(), threading.Event()

    def held(ctx, sending, verdict, value):
        if sending.kind == asked and not seen:
            assert value.reply.bytes > 0  # its size is known, whatever became of it
            seen.append(value)
            there.set()
            assert go.wait(WAIT)
        return settle(ctx, sending, verdict, value)

    monkeypatch.setattr(A, "settle", held)
    # Count this body alone. A second grant counts as a send, but only
    # the owner held here can start it.
    settings = RunSettings(max_workers=1) if kind == "a reply its check passes" else RunSettings()
    run = engine.start(query, settings=settings)
    try:
        assert there.wait(WAIT) and until(lambda: engine.sends_in_flight == 0, WAIT)
        table = seen[0].reply.table
        alive = 0 if table is None else table.body_bytes
        assert engine.supervisor.grants.bytes.held >= alive
        if kind != "a reply its check passes":
            assert alive == 0 and (table is None or table.n_rows == 0)  # nothing of it is kept
        else:
            assert engine.supervisor.grants.bytes.held > 0  # its body is kept, and counted
    finally:
        go.set()
    assert run.wait(WAIT) and run.state.terminal
    assert engine.close(WAIT) == () and engine.supervisor.grants.bytes.total == 0


def test_a_request_without_a_check_keeps_no_document(monkeypatch):
    case = county_case({"10": ["001"]})
    engine, settle, seen = scripted(case), A.settle, []

    def settled(ctx, sending, verdict, value):
        if sending.check is None:
            seen.append(value)
        return settle(ctx, sending, verdict, value)

    monkeypatch.setattr(A, "settle", settled)
    run = engine.start(case.query)
    assert run.wait(WAIT) and run.state == RunState.COMPLETED and engine.close(WAIT) == ()
    assert [(reply.outcome, reply.status, len(reply.document)) for reply in seen] == [("document", 200, 0)]


def test_a_key_check_keeps_no_body():
    clock = VirtualClock()
    transport, _ = http_transport(lambda request: HttpResponse(200, (), BODY), clock=clock)
    e = create_engine(Credential(TEST_KEY), clock=clock, transport=transport)
    values, real = [], e._carry

    def carried(*args, **kw):
        out = real(*args, **kw)
        values.append(out[1])
        return out

    e._carry = carried
    try:
        assert e.check_credential().accepted
        (reply,) = values
        assert reply.bytes == len(BODY) and (reply.table is None or reply.table.body_bytes == reply.table.n_rows == 0)
    finally:
        assert e.close(WAIT) == ()
        transport.close()


@pytest.mark.parametrize("said,held,other", [(10, 12, 90), (1, 40, 99), (10, 12, 88), (10, 12, 87)])
def test_a_body_larger_than_its_arrival_said_never_passes_the_engines_limit(said, held, other):
    s = Supervisor(4, 100)
    g = s.grants
    account = Account({"bytes_in_flight": 100})

    def ask(name, ceiling, of=None):
        return g.take(g.ask(g.requester(name, limit=100), S.Want(name, cancel=None, ceiling=ceiling, account=of),
                            threading.Event()))

    def work():
        one = ask("one", 60, account)
        one.shrink(said)
        two = ask("two", other)
        one.answered(held)
        body = account.hold_body(held)
        now = g.bytes.held
        room = said + other + (held - said) <= 100
        assert bool(body) == room and now == other + (held if room else said)
        if room:
            body.release()
        else:
            assert (body.limit, body.asked) == ("bytes_in_flight", held)
        one.abandon()
        two.abandon()

    caller = Caller(work)
    caller.start()
    assert caller.outcome() == (None, None)
    assert g.bytes.peak <= 100 and g.bytes.total == 0 and account.outstanding() == {}
    s.begin_close()


def test_a_run_whose_reply_is_larger_than_its_arrival_said_ends_naming_the_limit(monkeypatch):
    engine = world_engine()
    reads_whole(engine.transport)
    g, arrived, state = engine.supervisor.grants, P.Decoding.arrived, {}
    published = threading.Event()

    def short(self, received=None):
        if "-w0" in threading.current_thread().name and received and received > 100 and not state:
            wanted = arrived(self, received - 100)
            state["waiter"] = g.ask(g.requester("another"), S.Want("another", cancel=None, ceiling=g.bytes.limit - g.bytes.held),
                                    threading.Event())
            published.set()
            return wanted
        return arrived(self, received)

    monkeypatch.setattr(P.Decoding, "arrived", short)
    try:
        run = engine.start(case_query("counties"))
        # The helper itself can be in the queue before ask returns.
        assert published.wait(WAIT)
        waiter = state["waiter"]
        assert until(lambda: waiter.state == "granted" and (g.waiting() or run.state.terminal), WAIT)
        assert g.bytes.peak <= g.bytes.limit
        g.withdraw(waiter)
        assert run.wait(WAIT) and run.state == RunState.INCOMPLETE and g.bytes.peak <= g.bytes.limit
        assert "bytes_in_flight" in [w.failure.limit for w in run.result().coverage.work if w.failure is not None]
    finally:
        if "waiter" in state:
            g.withdraw(state["waiter"])
        left = engine.close(WAIT)
    assert left == () and g.bytes.total == 0


# --------------------------------------------------------------------------
# The moment of a reply
# --------------------------------------------------------------------------


class SlowSocket:
    """A connection whose timeout takes ``seconds`` to be put back."""

    def __init__(self, clock, seconds, times=99):
        self.clock, self.seconds, self.times, self.restored = clock, seconds, times, 0

    def bound(self, *args):
        return True

    def restore(self):
        self.restored += 1
        if self.restored <= self.times:
            self.clock.advance(self.seconds)
        return True


@pytest.mark.parametrize("seconds", [DEADLINE, DEADLINE + 0.001, 100.0])
def test_a_body_read_in_time_is_not_made_late_by_its_connection(bench, monkeypatch, seconds):
    clock = VirtualClock()
    sock = SlowSocket(clock, seconds)
    monkeypatch.setattr(H._Socket, "find", staticmethod(lambda raw: sock))
    b = bench(over_http(clock), clock)
    verdict, value = b.send()
    assert (verdict, sock.restored, clock.monotonic()) == ("reply", 1, seconds)
    assert (value.ended, value.reply.seconds, value.reply.bytes) == (0.0, 0.0, len(BODY)) and b.used() == 1


def test_a_run_loses_no_attempt_to_a_slow_connection(monkeypatch):
    clock = VirtualClock()
    engine, begin = world_engine(clock), A.begin
    sock = SlowSocket(clock, RunSettings().deadline + 1, times=1)

    def begun(ctx, sending):
        if sending.kind == "data":
            monkeypatch.setattr(H._Socket, "find", staticmethod(lambda raw: sock))
        return begin(ctx, sending)

    monkeypatch.setattr(A, "begin", begun)
    run = engine.start(case_query("counties"))
    assert run.wait(WAIT) and run.state == RunState.COMPLETED and sock.restored
    assert {a.outcome for w in run.result().coverage.work for a in w.attempts} == {"ok"}
    assert engine.close(WAIT) == ()


@pytest.mark.parametrize("status,headers", [(204, ()), (429, (("Retry-After", "3"),)), (200, ())])
def test_an_arrival_is_told_once_and_before_the_connection_is_seen_to(monkeypatch, status, headers):
    clock, order = VirtualClock(), []
    sock = SlowSocket(clock, 0.0)
    restore, release = sock.restore, H.HttpTransport._release
    sock.restore = lambda: (order.append("restored"), restore())[1]

    def released(response, whole):
        order.append("released")
        release(response, whole)

    monkeypatch.setattr(H._Socket, "find", staticmethod(lambda raw: sock))
    monkeypatch.setattr(H.HttpTransport, "_release", staticmethod(released))
    body = BODY if status == 200 else b""
    transport = over_http(clock, status=status, headers=headers, body=body)

    def arrive(received):
        order.append(("arrived", received))
        return True

    from .test_http_transport import data

    transport.send(data(), contract.SendContext(decoding=P.Decoding(P.Permit(), None, arrive)))
    transport.close()
    # A throttled reply's body is not read, so its connection's timeout was not touched.
    assert order == [("arrived", len(body))] + (["restored"] if status != 429 else []) + ["released"]


# --------------------------------------------------------------------------
# A send that never went out for want of time
# --------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["as its settings are read", "as it is checked"])
def test_a_send_whose_time_ends_before_it_is_handed_to_the_network_is_not_counted(bench, monkeypatch, where):
    import requests

    calls, clock = [], VirtualClock()

    def service(request):
        calls.append(request)
        return HttpResponse(200, (), BODY)

    transport = over_http(clock, service=service)
    if where == "as its settings are read":
        real = requests.Session.merge_environment_settings

        def slow(self, *args, **kw):
            out = real(self, *args, **kw)
            clock.advance(DEADLINE + 1)
            return out

        monkeypatch.setattr(requests.Session, "merge_environment_settings", slow)
    else:
        check = H.HttpTransport._check

        def checked(*args):
            check(*args)
            clock.advance(DEADLINE + 1)

        monkeypatch.setattr(H.HttpTransport, "_check", staticmethod(checked))
    said, send = [], transport.send

    def sending(request, context):
        said.append(send(request, context))
        return said[-1]

    monkeypatch.setattr(transport, "send", sending)
    b = bench(transport, clock)
    verdict, _ = b.send()
    assert verdict == "deadline" and calls == [] and b.used() == 0
    (reply,) = said
    assert (reply.outcome, reply.failure.kind, reply.failure.reason) == ("retryable", "connection_error", contract.EXPIRED_REASON)
    assert transport.throttle(contract.HOSTS[0]).version == 0  # it says nothing of the host


def test_a_send_whose_time_ends_once_the_adapter_has_it_stays_counted(bench):
    clock = VirtualClock()

    def service(request):
        clock.advance(DEADLINE + 1)
        return HttpResponse(200, (), BODY)

    b = bench(over_http(clock, service=service), clock)
    assert b.send()[0] == "deadline" and b.used() == 1


# --------------------------------------------------------------------------
# A moment that cannot be read
# --------------------------------------------------------------------------


class Unreadable(VirtualClock):
    """A clock that, when told so, cannot be read once on a send's thread."""

    broken = False

    def monotonic(self):
        if self.broken and threading.current_thread().name.startswith("cendat-send"):
            self.broken = False
            raise OSError("unreadable")
        return super().monotonic()


@pytest.mark.parametrize("late,verdict", [(1.0, "deadline"), (100.0, "deadline"), (0.0, "reply"), (-1.0, "reply")])
def test_a_reply_whose_moment_cannot_be_read_is_held_to_a_reading_made_after_it_was_seen(bench, monkeypatch, late, verdict):
    """The owner has read the clock and is about to look, when the reply
    comes: that reading is older than the reply."""
    clock, sampled, recorded = Unreadable(), threading.Event(), threading.Event()

    class Transport:
        def send(self, request, context):
            assert sampled.wait(WAIT)
            clock.advance(DEADLINE + late)
            clock.broken = True
            return Reply(outcome="empty", status=204)

    owner, decide, complete = threading.current_thread(), I._Attempt.decide, I._Attempt.complete

    def deciding(self, now):
        if threading.current_thread() is owner:
            sampled.set()
            assert recorded.wait(WAIT)
        return decide(self, now)

    def completed(self, outcome):
        out = complete(self, outcome)
        recorded.set()
        return out

    monkeypatch.setattr(I._Attempt, "decide", deciding)
    monkeypatch.setattr(I._Attempt, "complete", completed)
    b = bench(Transport(), clock)
    said, value = b.send()
    assert said == verdict and bool(b.checked) == (verdict == "reply")
    if verdict == "reply":
        assert value.ended == DEADLINE + late
