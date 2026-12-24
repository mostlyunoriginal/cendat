"""``ThrottleChanged``: its forms, old and new, how it is delivered, how it is
shown, and the test kit's transports that throttle."""

import pickle
import threading

import pytest

from cendat.contracts import Issue, Notice, PlanReady, Request, RunStarted, ThrottleChanged
from cendat.contracts import errors as E
from cendat.contracts.conformance import signature_problems
from cendat.contracts.transport import HOSTS, HostThrottle, SendContext, Transport
from cendat.engine.clock import VirtualClock
from cendat.engine.dispatch import EventDispatcher
from cendat.report import event_line
from cendat.testing import FakeCensusAPI, ThrottlingScenarioTransport, ThrottlingTransport, World

WAIT = 15
RUN = "r-0123456789abcdef"
API, TIGER = HOSTS


def _event(**fields):
    return ThrottleChanged(**{"run_id": RUN, "seq": 2, "at": 1.0, "host": API, "limit": 4, "reason": "throttled", **fields})


def test_the_event_says_no_limit_and_a_pause():
    assert _event().pause is None  # as it was made before it had one
    assert _event(limit=None).limit is None and _event(pause=30.0).pause == 30.0
    for bad in (dict(limit=0), dict(limit=True), dict(limit=1.5), dict(pause=0), dict(pause=-1.0), dict(pause=float("inf")),
                dict(pause="30")):
        with pytest.raises(ValueError):
            _event(**bad)


def test_a_copy_pickled_before_the_event_had_a_pause_still_reads():
    event = _event()
    make, args, state, *_ = event.__reduce_ex__(2)
    assert list(state)[-1] is None  # the pause, last: an older copy ends before it
    old = make(*args)
    old.__setstate__(list(state)[:-1])
    assert old == event and old.pause is None
    for new in (_event(pause=3.0), _event(limit=None)):
        assert pickle.loads(pickle.dumps(new)) == new


def test_the_latest_event_of_each_host_is_delivered():
    got, inside, go = [], threading.Event(), threading.Event()

    def callback(event):
        got.append(event)
        inside.set()
        assert go.wait(WAIT)

    d = EventDispatcher(RUN, callback)
    d.emit(RunStarted(run_id=RUN, seq=1, at=0.0, query_digest="sha256:0"))
    assert inside.wait(WAIT)
    for host, limit in ((API, 8), (TIGER, 2), (API, 4), (API, 3)):
        d.emit(_event(host=host, limit=limit))
    d.close()
    go.set()
    assert d.join(WAIT)
    assert [(e.host, e.limit) for e in got[1:]] == [(TIGER, 2), (API, 3)]


def test_what_is_called_before_the_last_events_goes_before_them():
    got = []
    d = EventDispatcher(RUN, got.append, start=False)
    d.before_last(lambda: d.emit(_event()))
    d.emit(RunStarted(run_id=RUN, seq=1, at=0.0, query_digest="sha256:0"))
    ready = PlanReady(run_id=RUN, seq=1, at=0.0, intents=1, work=1, requests_exact=1, requests_estimated=1)
    d.emit(ready)
    d.before_last(lambda: 1 / 0)  # a failure to tell stops nothing
    d.emit(ready)
    d.start()
    d.close()
    assert d.join(WAIT)
    assert [type(e).__name__ for e in got] == ["RunStarted", "ThrottleChanged", "PlanReady", "PlanReady"]


@pytest.mark.parametrize("fields,line", [
    ({}, "At most 4 requests at once to api.census.gov (throttled)"),
    (dict(limit=None, reason="recovered"), "No limit on requests at once to api.census.gov (recovered)"),
    (dict(pause=30.0), "At most 4 requests at once to api.census.gov, none for 30.0 s (throttled)"),
    (dict(limit=None, pause=7.25), "No limit on requests at once to api.census.gov, none for 7.2 s (throttled)"),
])
def test_the_console_says_it_in_words(fields, line):
    assert event_line(_event(**fields), verbose=True) == "    " + line and event_line(_event(**fields)) is None


def test_the_notice_of_lingering_sends_has_a_code_of_its_own():
    assert E.ENGINE_SENDS_LINGERING in E.NOTICE_CODES <= E.ISSUE_CODES
    event = Notice(run_id=RUN, seq=1, at=0.0, issue=Issue(code=E.ENGINE_SENDS_LINGERING, message="Every place is held."))
    assert event_line(event) == "  Notice: Every place is held."


def test_the_transports_that_throttle_keep_the_transports_protocol():
    clock = VirtualClock()
    transport = ThrottlingTransport(FakeCensusAPI(World()), clock=clock)
    for one in (transport, ThrottlingScenarioTransport(clock=clock)):
        assert signature_problems(one, Transport) == [] and one.throttle(API) == HostThrottle()
    transport.slow(TIGER, limit=2)
    transport.refuse(times=1, limit=1, pause=5.0)
    request = Request(endpoint="catalog")
    reply = transport.send(request, SendContext())
    assert (reply.status, reply.outcome, reply.retry_after) == (429, "retryable", 5.0)
    assert transport.throttle(API) == HostThrottle(limit=1, pause_until=5.0) and transport.throttle(TIGER).limit == 2
    assert transport.send(request, SendContext()).outcome == "document"
    clock.advance(5.0)
    assert transport.throttle(API) == HostThrottle(limit=1)
    transport.slow(limit=None)
    assert transport.throttle(API) == HostThrottle()
    with pytest.raises(ValueError, match="clock"):
        ThrottlingScenarioTransport()
