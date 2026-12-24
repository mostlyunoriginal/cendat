"""A place to send beside the engine's permit: the bytes given back as a reply
arrives, what a cancelled send counts for, a host heard from while nobody may
wait, the HTTP transport's own limit, and the catalog's and the boundary
service's replies decoded in turn."""

import threading

import pytest

from cendat.contracts import (
    AttemptFinished,
    Budgets,
    EngineSettings,
    FailureInfo,
    Reply,
    RunSettings,
    RunState,
    ThrottleChanged,
)
from cendat.contracts.transport import HOSTS, HostThrottle, cancelled_in_flight_reply, cancelled_reply
from cendat.engine import CancelToken, Credential, create_engine
from cendat.engine import attempts as A
from cendat.engine import budget as B
from cendat.engine import clock as clock_module
from cendat.engine import inflight
from cendat.engine import permit as P
from cendat.engine.boundaries import BoundaryService
from cendat.engine.clock import VirtualClock
from cendat.engine.http import HttpTransport
from cendat.engine.scheduler import Want
from cendat.engine.supervisor import Supervisor
from cendat.testing import (
    TEST_KEY,
    FakeCensusAPI,
    Gate,
    ReferenceEngine,
    Scenario,
    Stall,
    ThrottlingScenarioTransport,
    World,
    county_case,
)
from cendat.testing.fake_api import HttpResponse
from cendat.testing.http import http_transport
from cendat.testing.world import ACS5_2023, case_query

from .catalog_support import Caller, until
from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name
from .tigerweb_support import measured, ri_by_state

pytestmark = pytest.mark.usefixtures("delayed_threads")

WAIT = 15
KIB, MIB = 1024, 1024 * 1024
API, TIGER = HOSTS
ONE = {"10": ["001"]}


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    """Every periodic look an hour away: what completes was woken."""
    monkeypatch.setattr(inflight, "_RECHECK", 3600.0)
    monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)


@pytest.fixture
def make():
    made = []

    def build(*cases, **settings):
        clock = VirtualClock()
        e = ReferenceEngine(Scenario(*cases), Credential(TEST_KEY), clock=clock, transport=ThrottlingScenarioTransport(clock=clock),
                            settings=EngineSettings(**settings))
        made.append(e)
        return e

    yield build
    for e in made:
        e.close()


def _ended(run, e):
    assert run.wait(WAIT), f"{e.clock.held_back()}; waiting: {e.supervisor.grants.waiting()}"
    return run


def _sending(e, monkeypatch, replace):
    """The engine's data sends go through ``replace(real, request,
    context)``."""
    real = e.transport.send
    monkeypatch.setattr(e.transport, "send", lambda request, context: (
        replace(real, request, context) if request.endpoint == "data" else real(request, context)))


# --------------------------------------------------------------------------
# The arrival
# --------------------------------------------------------------------------


def test_a_reply_that_has_arrived_counts_for_its_body_alone_before_it_is_decoded(make, monkeypatch):
    case = county_case(ONE)
    e = make(case)
    inside, go, contexts = threading.Event(), threading.Event(), {}
    begin = A.begin

    def noted(ctx, sending):
        contexts[ctx.run_id] = ctx
        return begin(ctx, sending)

    monkeypatch.setattr(A, "begin", noted)

    def held(real, request, context):
        reply = real(request, context)
        assert context.decoding.arrived(reply.bytes)
        inside.set()
        assert go.wait(WAIT)
        return reply

    _sending(e, monkeypatch, held)
    run = e.start(case.query)
    try:
        assert inside.wait(WAIT)
        n = e.supervisor.grants.bytes.held
        assert 0 < n < 10 * KIB and contexts[run.id].account.outstanding()["bytes_in_flight"] == n
        assert e.in_flight() == 1  # its place it keeps
    finally:
        go.set()
    assert _ended(run, e).state == RunState.COMPLETED and e.supervisor.grants.bytes.total == 0


def test_bytes_given_back_at_an_arrival_let_nobody_through_before_the_host_has_spoken(make, monkeypatch):
    """A refusal with a body frees most of the engine's bytes as it arrives;
    whoever waits for them is granted only on what the host then says."""
    a, b = county_case(ONE, name="a"), county_case({"44": ["001"]}, name="b")
    e = make(a, b, bytes_in_flight=MIB)
    out, arrive, inside, go = (threading.Event() for _ in range(4))
    refused: list = []

    def held(real, request, context):
        if refused:
            return real(request, context)
        refused.append(1)
        out.set()
        assert arrive.wait(WAIT)
        assert context.decoding.arrived(50)
        inside.set()
        assert go.wait(WAIT)
        e.transport.slow(API, pause=30.0)
        return Reply(outcome="retryable", status=429, bytes=50, retry_after=30.0,
                     failure=FailureInfo(kind="server_error", retryable=True, reason="HTTP 429."))

    _sending(e, monkeypatch, held)
    settings, grants = RunSettings(budgets=Budgets(reply_bytes=768 * KIB, bytes_in_flight=128 * KIB)), e.supervisor.grants
    first = e.start(a.query, settings=settings)
    try:
        assert out.wait(WAIT)
        second = e.start(b.query, settings=settings)
        assert until(lambda: len(grants.waiting()) == 1, WAIT) and grants.bytes.held == 768 * KIB
        arrive.set()
        assert inside.wait(WAIT)
        assert grants.bytes.held == 50 and len(grants.waiting()) == 1  # there is room, and nobody has gone
        sent = len(e.transport.sent_at)
    finally:
        arrive.set()
        go.set()
    assert all(_ended(r, e).state == RunState.COMPLETED for r in (first, second))
    assert {at for _, at in e.transport.sent_at[sent:]} == {30.0} and e.clock.monotonic() == 30.0


def test_a_shrink_grants_nothing_and_is_the_same_said_twice():
    s = Supervisor(9, 100)
    g, clock = s.grants, VirtualClock()
    account = B.Account({"bytes_in_flight": 80})
    run, other = g.requester("run", limit=80), g.requester("other", clock=clock)

    class Host:
        said = HostThrottle()

        def throttle(self, host):
            return self.said

    hosts = Host()
    from cendat.contracts import Request

    host = g.host(hosts, Request(endpoint="catalog"), clock)
    grant = g.take(g.ask(run, Want("a", cancel=None, ceiling=80, account=account, host=host), threading.Event()))
    waits = g.ask(other, Want("b", cancel=None, ceiling=60, host=host), threading.Event())
    for _ in range(2):
        grant.shrink(10)
        assert g.bytes.held == 10 and account.outstanding() == {"bytes_in_flight": 10}
    grant.shrink(40)  # it only goes down
    assert g.bytes.held == 10 and waits.state == "waiting"
    hosts.said = HostThrottle(pause_until=5.0)  # what the same reply publishes
    out = []

    def rest():
        grant.answered(12)  # the completion knows better than the arrival
        out.append((waits.state, waits.until, g.bytes.held))
        body = account.hold_body(12)
        out.append((g.bytes.held, account.outstanding()))
        body.release()

    caller = Caller(rest)
    caller.start()
    assert caller.outcome()[1] is None
    assert out == [("waiting", 5.0, 10), (12, {"bytes_in_flight": 12})]
    grant.abandon()
    g.withdraw(waits)
    assert g.bytes.total == 0 and account.outstanding() == {}


# --------------------------------------------------------------------------
# Two ways to be cancelled
# --------------------------------------------------------------------------


@pytest.mark.parametrize("answer,counted", [(cancelled_reply, 0), (cancelled_in_flight_reply, 1)],
                         ids=["refused before dispatch", "stopped in flight"])
def test_only_a_send_that_never_went_out_is_not_counted(make, monkeypatch, answer, counted):
    case = county_case(ONE)
    e = make(case)
    inside, contexts = threading.Event(), {}
    begin = A.begin

    def noted(ctx, sending):
        contexts[ctx.run_id] = ctx
        return begin(ctx, sending)

    monkeypatch.setattr(A, "begin", noted)

    def held(real, request, context):
        inside.set()
        assert until(lambda: context.cancel.cancelled, WAIT)
        grants = e.supervisor.grants
        out.append(grants.host(e.transport, request, e.clock).out)
        return answer()

    out: list = []
    _sending(e, monkeypatch, held)
    run = e.start(case.query)
    assert inside.wait(WAIT)
    ctx = contexts[run.id]
    before = ctx.account.used("attempts")
    run.cancel()
    assert _ended(run, e).state == RunState.CANCELLED
    assert e.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
    # Either way the send was out to its host until it returned, and is not any more.
    grants = e.supervisor.grants
    assert out == [1] and [h.out for h in grants._hosts.values()] == [0] and grants.bytes.total == 0
    assert ctx.account.used("attempts") - (before - 1) == counted and ctx.account.outstanding() == {}


# --------------------------------------------------------------------------
# What there is to tell, and the run's lock
# --------------------------------------------------------------------------


def test_a_transport_that_blocks_as_it_is_asked_holds_up_nobody_who_reads_the_run(make, monkeypatch):
    """The run's last reply slowed the host while another thread makes the
    pass: the run asks the host itself, and is held there. Whoever reads its
    state is answered."""
    case = county_case(ONE)
    e = make(case)
    grants, go, asked, passer = e.supervisor.grants, threading.Event(), threading.Event(), []
    e.transport.refuse(pause=7.0, limit=2, when=lambda request, context: request.endpoint == "data")
    real = e.transport.throttle

    def throttle(host):
        said = real(host)
        me = threading.current_thread()
        if passer and (me is passer[0] or me.name.startswith("cendat-run-")):
            if me is not passer[0]:
                asked.set()
            assert go.wait(WAIT)
        return said

    def sending(send, request, context):
        host = grants.host(e.transport, request, e.clock)
        passer.append(Caller(grants.ask, grants.requester("other", clock=e.clock),
                             Want("other", cancel=None, ceiling=1, host=host), threading.Event()))
        passer[0].start()
        assert until(lambda: grants._passing, WAIT)
        return send(request, context)

    monkeypatch.setattr(e.transport, "throttle", throttle)
    _sending(e, monkeypatch, sending)
    events: list = []
    run = e.start(case.query, settings=RunSettings(retries=0), on_event=events.append)
    try:
        assert asked.wait(WAIT)
        reader = Caller(lambda: (run.wait(0), run.plan(0) is not None, run.state))
        reader.start()
        assert reader.outcome() == ((False, True, RunState.EXECUTING), None)
    finally:
        go.set()
    assert _ended(run, e).state == RunState.INCOMPLETE
    grants.withdraw(passer[0].outcome()[0])
    e.close(WAIT)
    names = [type(x) for x in events]
    assert names.index(AttemptFinished) < names.index(ThrottleChanged)
    assert [(x.limit, x.pause) for x in events if isinstance(x, ThrottleChanged)] == [(2, 7.0)]


# --------------------------------------------------------------------------
# The HTTP transport's own limit
# --------------------------------------------------------------------------


class Answers:
    """A service that answers each request with the next status."""

    def __init__(self):
        self.next = []

    def __call__(self, request):
        status, headers = self.next.pop(0) if self.next else (204, ())
        return HttpResponse(status, tuple(headers), b"")


def _over_http(limit, clock=None):
    from cendat.contracts import Request
    from cendat.contracts.transport import SendContext

    service = Answers()
    transport, _ = http_transport(service, clock=clock or VirtualClock(), max_in_flight=limit)

    def send(*statuses, headers=()):
        for status in statuses:
            service.next.append((status, headers))
            transport.send(Request(endpoint="catalog"), SendContext())

    return transport, send


def test_the_full_limit_moves_and_a_reduction_in_force_stays():
    transport, send = _over_http(32)
    changes: list = []
    transport.on_throttle(lambda *change: changes.append(change))
    try:
        transport.set_max_in_flight(64)
        assert transport.throttle(API).limit == 64 and changes == []  # never heard from: nothing changed for it
        transport.set_max_in_flight(32)
        send(503, 503, 503)
        assert transport.throttle_limit(API) == 4
        transport.set_max_in_flight(64)  # a reduction is not undone by the engine's own limit
        assert transport.throttle_limit(API) == 4 and transport.throttle_limit(TIGER) == 64
        send(*[204] * 20 * 30)
        assert transport.throttle_limit(API) == 34  # and it climbs past the old one
        changes.clear()
        transport.set_max_in_flight(8)
        assert transport.throttle_limit(API) == transport.throttle_limit(TIGER) == 8 and changes == [(API, 8, "throttled")]
        send(429)
        assert transport.throttle_limit(API) == 4  # half of the limit in force, not of an old one
        send(*[204] * 20 * 4)
        transport.set_max_in_flight(16)
        assert transport.throttle_limit(API) == 16 and changes[-1] == (API, 16, "recovered")  # back at full: it goes along
        for bad in (0, True, 2.0, None):
            with pytest.raises(ValueError):
                transport.set_max_in_flight(bad)
    finally:
        transport.close()


def test_a_pause_survives_a_change_of_the_limit():
    clock = VirtualClock()
    transport, send = _over_http(8, clock)
    try:
        send(429, headers=[("Retry-After", "30")])
        transport.set_max_in_flight(2)
        assert transport.throttle(API) == HostThrottle(limit=2, pause_until=30.0)
    finally:
        transport.close()


def test_the_engines_limit_moves_the_transports_and_is_no_news_of_the_host():
    clock = VirtualClock()
    transport, send = _over_http(2, clock)
    from cendat.contracts import Request

    e = create_engine(Credential(TEST_KEY), transport=transport, clock=clock, settings=EngineSettings(max_in_flight=2))
    try:
        grants, told = e.supervisor.grants, []
        run = grants.requester("run", clock=clock, tell=lambda cls, **f: told.append((f["limit"], f["pause"], f["reason"])))
        host = grants.host(transport, Request(endpoint="catalog"), clock)

        def ask():
            return grants.ask(run, Want("w", cancel=None, ceiling=1, host=host), threading.Event())

        asks = [ask() for _ in range(5)]
        assert [w.state for w in asks] == ["granted"] * 2 + ["waiting"] * 3
        e.set_sends_limit(4)
        assert [w.state for w in asks] == ["granted"] * 4 + ["waiting"] and transport.throttle_limit(API) == 4
        run.flush()
        assert told == []  # the host said nothing
        send(503)
        grants.look(host)
        run.flush()
        assert told == [(2, None, "throttled")]
        e.set_sends_limit(32)
        run.flush()
        assert len(told) == 1 and transport.throttle_limit(API) == 2 and asks[4].state == "waiting"
        for one in asks[:4]:
            grants.take(one).abandon()
        grants.take(asks[4]).abandon()
    finally:
        assert e.close(WAIT) == ()
        transport.close()


def test_a_pass_that_read_the_old_limit_reads_the_moved_one():
    clock = VirtualClock()
    transport, _ = _over_http(2, clock)
    from cendat.contracts import Request

    e = create_engine(Credential(TEST_KEY), transport=transport, clock=clock, settings=EngineSettings(max_in_flight=2))
    inside, go, passer, real = threading.Event(), threading.Event(), [], transport.throttle

    def throttle(host):
        said = real(host)
        if passer and threading.current_thread() is passer[0]:
            inside.set()
            assert go.wait(WAIT)
        return said

    transport.throttle = throttle
    try:
        grants, told = e.supervisor.grants, []
        run = grants.requester("run", clock=clock, tell=lambda cls, **f: told.append(f))
        host = grants.host(transport, Request(endpoint="catalog"), clock)

        def ask():
            return grants.ask(run, Want("w", cancel=None, ceiling=1, host=host), threading.Event())

        asks = [ask() for _ in range(2)]
        passer.append(Caller(ask))
        passer[0].start()
        assert inside.wait(WAIT)
        e.set_sends_limit(3)
        go.set()
        asks.append(passer[0].outcome()[0])
        run.flush()
        assert [w.state for w in asks] == ["granted"] * 3 and told == [] and host.limit == host.highest == 3
        for one in asks:
            grants.take(one).abandon()
    finally:
        go.set()
        assert e.close(WAIT) == ()
        transport.close()


# --------------------------------------------------------------------------
# The catalog's and the boundary service's replies, and the permit
# --------------------------------------------------------------------------


@pytest.fixture
def production():
    """An engine over the real HTTP transport and the fake services."""
    made = []

    def build(**settings):
        clock = VirtualClock()
        transport, _ = http_transport(FakeCensusAPI(World()), clock=clock)
        e = create_engine(Credential(TEST_KEY), transport=transport, clock=clock, settings=EngineSettings(**settings))
        made.append(e)
        return e

    yield build
    for e in made:
        assert e.close(WAIT) == ()
        e.transport.close()


@pytest.fixture
def boundaries():
    fake = measured()
    transport, _ = http_transport(lambda request: fake.answer(request.url), clock=VirtualClock())
    s = Supervisor(1)
    svc = BoundaryService(transport, clock=VirtualClock(), supervisor=s)
    yield svc, P.permit_of(s.timers(svc._clock))
    for token in s.begin_close():
        token.cancel()
    assert s.wait_empty(lambda: 5.0) == ()
    transport.close()


@pytest.mark.parametrize("call", ["products", "scan's products", "scan's read"])
@pytest.mark.parametrize("taken", [False, True], ids=["", "every place taken"])
def test_the_catalog_is_read_inside_a_lent_turn(production, call, taken):
    """Cold metadata: the fetch needs a place, and the permit to decode."""
    e = production(max_in_flight=1)
    place = e.supervisor.admit_send("another send", run_id=None, cancel=None) if taken else None

    def read():
        with e.turn() as turn:
            if call == "products":
                value = e.catalog.products()
            else:
                with e.catalog_scan() as scan:
                    value = scan.products()
                    if "read" in call:
                        turn.step()  # it has the permit again as it asks
                        value = (scan.read(ACS5_2023),)
            turn.step()
            assert P.held()
            return len(value)

    caller = Caller(read)
    caller.start()
    if taken:
        assert until(lambda: len(e.supervisor.grants.waiting()) == 1, WAIT)
        with e.turn():  # the caller's turn is aside: another has the permit meanwhile
            pass
        place.end()
    value, error = caller.outcome()
    assert error is None and value > 0 and P.permit_of(e._timers)._holder is None


def test_a_caller_inside_a_turn_joins_a_fetch_already_under_way(production):
    """The fetch another caller began waits for its place, then for the
    permit, which who joins it had as it asked."""
    e = production(max_in_flight=1)
    place = e.supervisor.admit_send("another send", run_id=None, cancel=None)
    first = Caller(e.catalog.products)
    first.start()
    assert until(lambda: len(e.supervisor.grants.waiting()) == 1, WAIT)

    def join():
        with e.turn():
            return e.catalog.products()

    second = Caller(join)
    second.start()
    assert until(lambda: e.catalog.pending()[0][1] == 2, WAIT)
    place.end()
    assert first.outcome()[0] == second.outcome()[0] and first.error is None


def test_a_boundary_fetch_is_made_inside_a_turn(boundaries):
    svc, permit = boundaries

    def fetch():
        with permit.turn(lent=True) as turn:
            value = svc.fetch(ri_by_state())
            turn.step()
            return value.complete

    caller = Caller(fetch)
    caller.start()
    assert caller.outcome() == (True, None) and permit._holder is None


def test_a_catalogs_reply_is_decoded_in_its_turn_among_a_runs(production):
    """Someone holds the permit; a run's reply and a fetch's wait for it, in
    the order they arrived, and each is given it."""
    e = production()
    query = case_query("counties")
    e.plan(query)  # the run's own metadata is read
    permit, order = P.permit_of(e._timers), []
    real = permit._grant

    def grant(root, thread):
        if thread is not None:
            order.append(thread.name)
        real(root, thread)

    permit._grant = grant
    with permit.turn():
        order.clear()
        starter = Caller(e.start, query)  # on this thread it would put the turn aside
        starter.start()
        run = starter.outcome()[0]
        assert until(lambda: permit.waiting == 1, WAIT)
        reader = Caller(lambda: (e.catalog.refresh(), e.catalog.products())[1])
        reader.start()
        assert until(lambda: permit.waiting == 2, WAIT)
        assert not run.wait(0)
    assert _ended(run, e).state == RunState.COMPLETED and reader.outcome()[1] is None
    assert "-w" in order[0] and order[1].startswith("cendat-fetch-")


def test_a_boundary_reply_is_decoded_in_its_turn(boundaries):
    svc, permit = boundaries
    with permit.turn():
        caller = Caller(svc.fetch, ri_by_state())
        caller.start()
        assert until(lambda: permit.waiting == 1, WAIT)
    assert caller.outcome()[0].complete


def test_a_fetch_whose_reply_waits_for_the_permit_is_cancelled_at_once(production):
    e = production()
    token = CancelToken()
    with e.turn() as turn:
        reader = Caller(e.catalog.products, cancel=token)
        reader.start()
        assert until(lambda: P.permit_of(e._timers).waiting == 1, WAIT)
        token.cancel()
        with turn.aside():
            assert reader.outcome()[1].codes == ("operation.cancelled",)
