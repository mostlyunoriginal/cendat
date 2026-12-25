"""How the HTTP transport reads a response: the integrity of a compressed
body, a deadline and a cancel that hold while bytes trickle in, a throttled
reply that keeps what its headers said, what becomes of a reply's cookies and
of its connection, the encodings accepted, the bytes held while reading, and
a body cut short of its ``Content-Length``.

Every response here is built as ``requests``' own adapter builds it
(``HTTPAdapter.build_response`` over a ``urllib3`` response); no socket is
opened. A body that arrives slowly does so on a virtual clock: nothing here
sleeps or depends on today's date.
"""

from __future__ import annotations

import gzip
import http.client
import io
import json
import tracemalloc
import zlib

import pytest
import requests
import urllib3

import cendat.engine.http as http_module
from cendat.contracts import ProductRef, Reply, Request
from cendat.contracts.transport import SendContext
from cendat.engine import Credential, HttpTransport
from cendat.engine.clock import VirtualClock
from cendat.engine.http import CHUNK, HEALTHY_TO_RAISE
from cendat.testing import TEST_KEY, HttpResponse
from cendat.testing.http import FakeCensusAdapter, NetworkFault, http_transport

ACS = ProductRef(dataset="acs/acs5", vintage=2023)
KEY = Credential(TEST_KEY)
TABLE = b'[["NAME","state"],["Rhode Island","44"]]'


def data(codes=("44",)):
    return Request(endpoint="data", product=ACS, get=("NAME",), for_=("state", codes))


def ctx(**kw):
    kw.setdefault("credential", KEY)
    return SendContext(**kw)


def answering(status=200, headers=(), body=b""):
    response = HttpResponse(status, tuple(headers), body)
    return lambda request: response


# --------------------------------------------------------------------------
# Test doubles: a connection, a pool that records what is given back to it,
# and an adapter over a body object of the test's own
# --------------------------------------------------------------------------


class Connection:
    """A connection that knows whether it was closed."""

    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class Pool:
    """A connection pool that records each connection given back to it, and
    whether it was closed then."""

    def __init__(self):
        self.returned = []

    def _put_conn(self, conn):
        self.returned.append((conn, conn.closed))


class Serving(requests.adapters.BaseAdapter):
    """An adapter answering with ``status`` and ``headers`` over a new body
    object from ``body_of()`` on each send, built as ``requests``' adapter
    builds a response; with a pool and a connection when ``pool`` is given,
    and ``urllib3``'s own check of the ``Content-Length`` on or off."""

    def __init__(self, status, headers, body_of, *, pool=None, enforce=True):
        super().__init__()
        self.status, self.headers, self.body_of = status, list(headers), body_of
        self.pool, self.enforce = pool, enforce
        self.connections = []
        self.sent = 0

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        self.sent += 1
        connection = Connection() if self.pool is not None else None
        self.connections.append(connection)
        raw = urllib3.HTTPResponse(body=self.body_of(), headers=self.headers, status=self.status, reason="", preload_content=False,
                                   decode_content=False, enforce_content_length=self.enforce, pool=self.pool,
                                   connection=connection)
        return requests.adapters.HTTPAdapter.build_response(self, request, raw)

    def close(self):
        pass


class Wire(io.RawIOBase):
    """A body as a socket file gives it: ``read(n)`` waits for ``n`` bytes or
    the end, as a buffered socket file does; ``read1(n)`` gives what has
    arrived, at most ``piece`` bytes. Each byte arrives ``step`` seconds of
    ``clock`` after the one before. ``never``: any read fails the test."""

    def __init__(self, data, *, piece=None, clock=None, step=0.0, never=False):
        super().__init__()
        self.data, self.at = data, 0
        self.piece = piece or len(data) or 1
        self.clock, self.step, self.never = clock, step, never
        self.reads = 0

    def readable(self):
        return True

    def _take(self, n):
        assert not self.never, "the body was read"
        self.reads += 1
        out = self.data[self.at:self.at + n]
        if self.clock is not None:
            self.clock.advance(self.step * len(out))
        self.at += len(out)
        return out

    def read(self, n=-1):
        left = len(self.data) - self.at
        return self._take(left if n is None or n < 0 else min(n, left))

    def read1(self, n=-1):
        left = len(self.data) - self.at
        return self._take(min(self.piece, left if n is None or n < 0 else min(n, left)))

    def readinto(self, b):  # pragma: no cover - urllib3 calls read() or read1()
        out = self.read(len(b))
        b[:len(out)] = out
        return len(out)


def serve(adapter, *, clock=None):
    return HttpTransport(clock=clock, adapter=lambda origin: adapter)


# --------------------------------------------------------------------------
# A damaged gzip member never becomes data
# --------------------------------------------------------------------------


def stored_member(payload: bytes) -> bytes:
    """A gzip member whose data is stored as it is (so one byte of it can be
    changed without touching its check)."""
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=0, mtime=0) as f:
        f.write(payload)
    return out.getvalue()


FIRST = b'[["NAME","B01001_001E","state"],["Rhode Island","1097379","44"],'
SECOND = b'["Delaware","987654321","10"]]'
WHOLE = stored_member(FIRST) + stored_member(SECOND)
DAMAGED = WHOLE.replace(b"987654321", b"987654322")
SECOND_AT = len(stored_member(FIRST))


def decoded(body, *cuts):
    """The body through the gzip decoder, fed in the pieces ``cuts`` make."""
    decoder = http_module._Decoder("gzip")
    out = []
    edges = [0, *cuts, len(body)]
    for a, b in zip(edges, edges[1:]):
        out += list(decoder.feed(body[a:b]))
    out += list(decoder.flush())
    return b"".join(out)


def test_a_two_member_body_decodes_whole_at_every_split():
    for at in range(1, len(WHOLE)):
        assert decoded(WHOLE, at) == FIRST + SECOND, at


def test_a_damaged_second_member_is_refused_at_every_split():
    assert DAMAGED != WHOLE and len(DAMAGED) == len(WHOLE)
    with pytest.raises(Exception):
        gzip.decompress(DAMAGED)  # the standard library refuses it too
    for at in range(1, len(DAMAGED)):
        with pytest.raises(http_module._Undecodable):
            decoded(DAMAGED, at)
    with pytest.raises(http_module._Undecodable):
        decoded(DAMAGED, *range(1, len(DAMAGED)))  # a byte at a time


def test_a_truncated_second_member_is_refused_at_every_split():
    for cut in range(SECOND_AT + 1, len(WHOLE)):
        body = WHOLE[:cut]
        for at in range(1, len(body), 7):
            with pytest.raises(http_module._Undecodable):
                decoded(body, at)
        with pytest.raises(http_module._Undecodable):
            decoded(body)


def test_a_lone_first_byte_of_a_member_after_a_complete_one_is_refused():
    with pytest.raises(http_module._Undecodable):
        decoded(WHOLE[:SECOND_AT] + b"\x1f")


def test_bytes_after_a_member_that_do_not_begin_another_are_still_ignored():
    member = stored_member(TABLE)
    for tail in (b"\x00" * 10, b"trailing", b"\x1f\x00rest", b"x"):
        body = member + tail
        for at in range(1, len(body)):
            assert decoded(body, at) == TABLE, (tail, at)


@pytest.mark.parametrize("body", [DAMAGED, WHOLE[:-8], WHOLE[:-1], WHOLE[:SECOND_AT + 5]], ids=["damaged", "cut-8", "cut-1", "cut-head"])
@pytest.mark.parametrize("piece", [1, 8, len(WHOLE) - 8, 4096])
def test_through_the_transport_a_damaged_or_truncated_member_is_never_a_table(body, piece):
    adapter = Serving(200, [("Content-Encoding", "gzip")], lambda: Wire(body, piece=piece))
    transport = serve(adapter)
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    assert reply.table is None and reply.outcome == "retryable" and "compressed" in reply.failure.reason


# --------------------------------------------------------------------------
# The deadline and the cancel hold while bytes trickle in
# --------------------------------------------------------------------------


def test_a_body_arriving_a_byte_at_a_time_ends_at_the_deadline_not_at_its_end():
    """Each byte arrives inside the no-bytes timeout, so only the deadline
    can end the send: it is noticed within one arrival of passing."""
    clock = VirtualClock()
    body = json.dumps([["NAME", "state"]] + [[f"P{i}", "44"] for i in range(200)]).encode()
    adapter = Serving(200, [("Content-Length", str(len(body)))], lambda: Wire(body, piece=1, clock=clock, step=0.05))
    transport = serve(adapter, clock=clock)
    try:
        reply = transport.send(data(), ctx(timeout=1.0, deadline=1.0))
    finally:
        transport.close()
    assert reply.failure is not None and "deadline" in reply.failure.reason
    assert clock.monotonic() <= 1.0 + 0.05 + 1e-9, clock.monotonic()
    assert reply.bytes <= 21


def test_a_cancel_is_noticed_while_a_body_trickles_in():
    clock = VirtualClock()

    class AtHalfASecond:
        @property
        def cancelled(self):
            return clock.monotonic() >= 0.5

    body = json.dumps([["NAME", "state"]] + [[f"P{i}", "44"] for i in range(200)]).encode()
    adapter = Serving(200, [], lambda: Wire(body, piece=1, clock=clock, step=0.05))
    transport = serve(adapter, clock=clock)
    try:
        reply = transport.send(data(), ctx(timeout=1.0, deadline=100.0, cancel=AtHalfASecond()))
    finally:
        transport.close()
    assert "cancelled" in reply.failure.reason
    assert clock.monotonic() <= 0.5 + 0.05 + 1e-9


class Stepping:
    """A clock that moves ``step`` seconds each time it is read."""

    def __init__(self, step):
        self.step, self.now = step, 0.0

    def monotonic(self):
        self.now += self.step
        return self.now


def test_the_deadline_is_checked_between_decompression_steps():
    """One read of a small compressed body expands into many steps: the
    deadline is read between them, not only between reads."""
    packer = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    wire = packer.compress(b"[" + b" " * (60 * CHUNK) + b"]") + packer.flush()
    assert len(wire) < CHUNK
    adapter = Serving(200, [("Content-Encoding", "gzip")], lambda: Wire(wire))
    transport = serve(adapter, clock=Stepping(1.0))
    try:
        reply = transport.send(data(), ctx(timeout=5.0, deadline=10.0))
    finally:
        transport.close()
    assert "deadline" in reply.failure.reason
    assert reply.bytes <= 12 * CHUNK, reply.bytes


def test_a_cancel_while_the_environment_settings_are_merged_sends_nothing(monkeypatch):
    transport, adapter = http_transport()
    merge = requests.Session.merge_environment_settings

    class Token:
        cancelled = False

    token = Token()

    def cancelling(self, *args):
        token.cancelled = True
        return merge(self, *args)

    monkeypatch.setattr(requests.Session, "merge_environment_settings", cancelling)
    try:
        reply = transport.send(data(), ctx(cancel=token))
    finally:
        transport.close()
    assert "cancelled" in reply.failure.reason and adapter.seen() == ()


def test_a_deadline_passed_while_the_environment_settings_are_merged_sends_nothing(monkeypatch):
    clock = VirtualClock()
    adapter = FakeCensusAdapter(answering(200, [], TABLE))
    transport = serve(adapter, clock=clock)
    merge = requests.Session.merge_environment_settings

    def slow(self, *args):
        clock.advance(31.0)
        return merge(self, *args)

    monkeypatch.setattr(requests.Session, "merge_environment_settings", slow)
    try:
        reply = transport.send(data(), ctx(timeout=30.0, deadline=30.0))
    finally:
        transport.close()
    assert "deadline" in reply.failure.reason and adapter.seen() == ()


# --------------------------------------------------------------------------
# A throttled reply keeps what its headers said
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("trouble", ["read_timeout", "cut_short", "too_large"])
def test_a_throttled_reply_whose_body_fails_is_still_that_status_and_its_wait(status, trouble):
    transport, adapter = http_transport(answering(status, [("Retry-After", "7")], b"busy " * 200), max_in_flight=8, chunk_size=16)
    if trouble != "too_large":
        adapter.add(NetworkFault(trouble, after=5))
    changes = []
    transport.on_throttle(lambda *c: changes.append(c))
    try:
        reply = transport.send(data(), ctx(max_reply_bytes=10 if trouble == "too_large" else 1 << 20))
    finally:
        transport.close()
    assert reply.status == status and reply.outcome == "retryable" and reply.failure.kind == "server_error"
    assert reply.retry_after == 7.0
    assert changes == [("api.census.gov", 4, "throttled")]


@pytest.mark.parametrize("status", [429, 503])
def test_a_throttled_reply_is_not_waited_for_and_its_connection_is_not_reused(status):
    pool = Pool()
    adapter = Serving(status, [("Retry-After", "3"), ("Content-Length", "100")], lambda: Wire(b"x" * 100, never=True), pool=pool)
    transport = serve(adapter)
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    assert reply.status == status and reply.retry_after == 3.0 and reply.bytes == 0
    assert adapter.connections[0].closed
    assert all(closed for _, closed in pool.returned), pool.returned


def throttled(statuses):
    queue = list(statuses)

    def service(request):
        status = queue.pop(0) if queue else 200
        if status == "refused":
            raise AssertionError("unreachable: the fault answers first")
        return HttpResponse(status, (), TABLE if status == 200 else b"")

    return service


def test_a_204_counts_as_healthy():
    transport, _ = http_transport(throttled([503] + [204] * HEALTHY_TO_RAISE), max_in_flight=4)
    changes = []
    transport.on_throttle(lambda *c: changes.append(c))
    try:
        for _ in range(1 + HEALTHY_TO_RAISE):
            transport.send(data(), ctx())
    finally:
        transport.close()
    assert changes == [("api.census.gov", 2, "throttled"), ("api.census.gov", 3, "recovered")]


@pytest.mark.parametrize("breaker", ["404", "refused", "error_object", "500"])
def test_any_reply_that_is_not_healthy_ends_the_run_of_healthy_ones(breaker):
    run = HEALTHY_TO_RAISE - 1
    statuses = [503] + [200] * run + ["x"] + [200] * run
    responses = {"404": HttpResponse(404, (), b"<html>no</html>"), "500": HttpResponse(500, (), b""),
                 "error_object": HttpResponse(200, (), b'{"error": "unknown variable"}')}
    queue = list(statuses)

    def service(request):
        status = queue.pop(0) if queue else 200
        if status == "x":
            return responses[breaker]
        return HttpResponse(status, (), TABLE if status == 200 else b"")

    transport, adapter = http_transport(service, max_in_flight=4)
    changes = []
    transport.on_throttle(lambda *c: changes.append(c))
    try:
        for i in range(len(statuses)):
            if statuses[i] == "x" and breaker == "refused":
                queue.pop(0)
                adapter.add(NetworkFault("refused", times=1))
            transport.send(data(), ctx())
        assert changes == [("api.census.gov", 2, "throttled")]
        transport.send(data(), ctx())
        assert changes[-1] == ("api.census.gov", 3, "recovered")
    finally:
        transport.close()


def test_a_callback_that_reads_the_limit_back_does_not_block():
    import threading

    transport, _ = http_transport(throttled([503]), max_in_flight=8)
    read_back = []
    transport.on_throttle(lambda host, limit, why: read_back.append(transport.throttle_limit(host)))
    worker = threading.Thread(target=transport.send, args=(data(), ctx()), daemon=True)
    worker.start()
    worker.join(10.0)
    try:
        assert not worker.is_alive(), "the callback blocked on the throttle's lock"
        assert read_back == [4]
    finally:
        transport.close()


# --------------------------------------------------------------------------
# Cookies and connections
# --------------------------------------------------------------------------


def test_the_kits_adapter_extracts_a_reply_cookie_as_requests_does():
    """The test kit's adapter builds its responses as the real one: a
    ``Set-Cookie`` lands in the response's own jar."""
    adapter = FakeCensusAdapter(answering(200, [], TABLE))
    adapter.add(NetworkFault("set_cookie", cookie="session=abc123; Path=/"))
    prepared = requests.Request("GET", "https://api.census.gov/data.json").prepare()
    response = adapter.send(prepared, stream=True)
    assert [c.name for c in response.cookies] == ["session"]


class Keeping(FakeCensusAdapter):
    """The kit's adapter, keeping every response it gave."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.responses = []

    def send(self, *args, **kwargs):
        response = super().send(*args, **kwargs)
        self.responses.append(response)
        return response


def test_a_reply_cookie_is_emptied_from_the_response_and_never_reaches_the_session():
    url = "https://api.census.gov/data/2023/acs/acs5?get=NAME&key=" + TEST_KEY
    adapter = Keeping(answering(302, [("Location", "https://api.census.gov/data/invalid_key.html"), ("X-DataWebAPI-KeyError", "1"),
                                     ("Set-Cookie", f"originalReferer={url}")], b""))
    adapter.add(NetworkFault("set_cookie", cookie="session=abc123; Path=/"))
    transport = serve(adapter)
    try:
        reply = transport.send(data(), ctx())
        assert reply.outcome == "key_refused"
        assert transport.send(data(), ctx()).outcome == "key_refused"
        assert len(adapter.responses) == 2 and all(len(r.cookies) == 0 for r in adapter.responses)
        for session in transport._sessions.values():
            assert len(session.cookies) == 0
        assert not any(n.lower() == "cookie" for s in adapter.seen() for n, _ in s.headers)
    finally:
        transport.close()


def test_a_connection_goes_back_to_the_pool_only_when_its_reply_was_read_to_the_end():
    pool = Pool()
    adapter = Serving(200, [("Content-Length", str(len(TABLE)))], lambda: Wire(TABLE, piece=7), pool=pool)
    transport = serve(adapter)
    try:
        assert transport.send(data(), ctx()).outcome == "table"
    finally:
        transport.close()
    assert pool.returned == [(adapter.connections[0], False)]


@pytest.mark.parametrize("case", ["too_large", "undecodable", "cancelled", "deadline", "unaccepted_encoding"])
def test_a_connection_abandoned_before_the_end_of_its_reply_is_closed_never_reused(case):
    pool = Pool()
    clock = VirtualClock()
    body = json.dumps([["NAME", "state"]] + [[f"P{i}", "44"] for i in range(200)]).encode()
    headers = {"undecodable": [("Content-Encoding", "gzip")], "unaccepted_encoding": [("Content-Encoding", "br")]}.get(case, [])

    class Soon:
        @property
        def cancelled(self):
            return clock.monotonic() > 0.2

    adapter = Serving(200, headers, lambda: Wire(body, piece=16, clock=clock, step=0.001), pool=pool)
    transport = serve(adapter, clock=clock)
    context = {"too_large": ctx(max_reply_bytes=50), "cancelled": ctx(cancel=Soon(), deadline=100.0),
               "deadline": ctx(timeout=0.2, deadline=0.2)}.get(case, ctx())
    try:
        reply = transport.send(data(), context)
    finally:
        transport.close()
    assert reply.failure is not None and reply.table is None
    assert adapter.connections[0].closed
    assert all(closed for _, closed in pool.returned), pool.returned


# --------------------------------------------------------------------------
# Encodings
# --------------------------------------------------------------------------


def test_more_than_two_encoding_layers_is_a_failed_reply_of_its_own():
    body = TABLE
    for _ in range(3):
        body = gzip.compress(body)
    transport, _ = http_transport(answering(200, [("Content-Encoding", "gzip, gzip, gzip")], body))
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    assert reply.table is None and reply.failure.kind == "connection_error" and "encod" in reply.failure.reason
    two = gzip.compress(gzip.compress(TABLE))
    transport, _ = http_transport(answering(200, [("Content-Encoding", "gzip, gzip")], two))
    try:
        assert transport.send(data(), ctx()).outcome == "table"
    finally:
        transport.close()


@pytest.mark.parametrize("name", ["br", "compress", "zstd", "gzip, br"])
def test_an_encoding_the_request_did_not_ask_for_is_a_failed_reply_even_if_the_bytes_would_decode(name):
    transport, _ = http_transport(answering(200, [("Content-Encoding", name)], TABLE))
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    assert reply.table is None and reply.failure.kind == "connection_error" and "encod" in reply.failure.reason


def test_an_empty_body_with_an_encoding_not_asked_for_has_nothing_to_decode():
    headers = [("Content-Encoding", "br"), ("X-DataWebAPI-KeyError", "1"), ("Location", "https://api.census.gov/data/invalid_key.html")]
    transport, _ = http_transport(answering(302, headers, b""))
    try:
        assert transport.send(data(), ctx()).outcome == "key_refused"
    finally:
        transport.close()


def test_what_one_layer_makes_for_the_next_is_bounded_by_the_ceiling():
    """The inner layer is a gzip member followed by a long run of bytes that
    do not begin another member (ignored): the final body is small, but the
    layer before it makes far more than the ceiling."""
    inner = gzip.compress(TABLE) + b"\x00" * (4 * 1024 * 1024)
    wire = zlib.compress(inner, 9)
    assert len(wire) < 10_000
    transport, _ = http_transport(answering(200, [("Content-Encoding", "gzip, deflate")], wire))
    try:
        reply = transport.send(data(), ctx(max_reply_bytes=64 * 1024))
    finally:
        transport.close()
    assert reply.failure is not None and reply.failure.kind == "reply_too_large", reply


# --------------------------------------------------------------------------
# The bytes held while reading, and the Content-Length
# --------------------------------------------------------------------------


def test_a_body_short_of_its_content_length_is_cut_short_even_when_urllib3_does_not_check():
    adapter = Serving(200, [("Content-Length", str(len(TABLE) + 20))], lambda: Wire(TABLE, piece=5), enforce=False)
    transport = serve(adapter)
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    assert reply.table is None and reply.failure.kind == "connection_error" and "ended before" in reply.failure.reason


def test_a_body_that_matches_its_content_length_is_read_whole():
    adapter = Serving(200, [("Content-Length", str(len(TABLE)))], lambda: Wire(TABLE, piece=5), enforce=False)
    transport = serve(adapter)
    try:
        assert transport.send(data(), ctx()).outcome == "table"
    finally:
        transport.close()


def test_the_body_is_held_once_while_it_is_read(monkeypatch):
    """The bytes read are held in one buffer, handed to the decoder as they
    are: the peak while reading is about the body, not twice it."""
    size = 4 * 1024 * 1024
    body = b"[" + b" " * (size - 2) + b"]"
    adapter = Serving(200, [], lambda: Wire(body, piece=CHUNK))
    seen = []

    def decode(**kw):
        seen.append(len(kw["body"]))
        return Reply(outcome="empty", status=204)

    monkeypatch.setattr(http_module, "decode_reply", decode)
    transport = serve(adapter)
    try:
        transport.send(data(), ctx())  # warm: sessions and imports
        tracemalloc.start()
        transport.send(data(), ctx())
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        transport.close()
    assert seen == [size, size]
    assert peak < 1.5 * size, peak


def test_a_failed_read_returns_no_body(monkeypatch):
    calls = []
    monkeypatch.setattr(http_module, "decode_reply", lambda **kw: calls.append(kw) or Reply(outcome="empty", status=204))
    transport, adapter = http_transport(answering(200, [], TABLE * 100), chunk_size=16)
    adapter.add(NetworkFault("cut_short", after=50))
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    assert calls == [] and reply.failure.kind == "connection_error" and reply.bytes == 50


class OldRaw(urllib3.HTTPResponse):
    """A ``urllib3`` response shaped as 1.26's: no ``read1`` of its own (the
    ``http.client`` response under it, ``_fp``, has one), and a ``read``
    that must not be used (it waits for a whole chunk)."""

    read1 = None

    def read(self, *args, **kwargs):
        raise AssertionError("read() waits for a whole chunk: read1 of the response under it is used")


def test_on_the_older_urllib3_the_response_under_it_is_read_as_bytes_arrive():
    clock = VirtualClock()
    body = json.dumps([["NAME", "state"]] + [[f"P{i}", "44"] for i in range(200)]).encode()

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.raw = OldRaw(body=Wire(body, piece=1, clock=clock, step=0.05), headers=[], status=200, preload_content=False,
                                  decode_content=False)
            return response

        def close(self):
            pass

    transport = serve(Adapter(), clock=clock)
    try:
        reply = transport.send(data(), ctx(timeout=1.0, deadline=1.0))
        clock.advance(-clock.monotonic())
        whole = transport.send(data(), ctx(timeout=1.0, deadline=1000.0))
    finally:
        transport.close()
    assert "deadline" in reply.failure.reason and reply.bytes <= 21
    assert whole.outcome == "table"


def test_a_cancel_after_the_last_byte_is_still_a_cancel_and_the_connection_goes_back():
    pool = Pool()
    wires = []

    def wire():
        wires.append(Wire(TABLE))
        return wires[-1]

    class AfterTheEnd:
        @property
        def cancelled(self):
            return bool(wires) and wires[-1].reads >= 2  # the read that found the end

    adapter = Serving(200, [], wire, pool=pool)
    transport = serve(adapter)
    try:
        reply = transport.send(data(), ctx(cancel=AfterTheEnd()))
    finally:
        transport.close()
    assert "cancelled" in reply.failure.reason and reply.bytes == len(TABLE)
    assert pool.returned == [(adapter.connections[0], False)]


def test_a_response_whose_cookie_jar_cannot_be_emptied_gets_an_empty_one():
    class Stuck:
        def clear(self):
            raise RuntimeError("cannot")

    class Adapter(requests.adapters.BaseAdapter):
        def __init__(self):
            super().__init__()
            self.response = None

        def send(self, request, **kwargs):
            response = requests.Response()
            response.status_code, response.raw = 200, Wire(TABLE)
            response.cookies = Stuck()
            self.response = response
            return response

        def close(self):
            pass

    adapter = Adapter()
    transport = serve(adapter)
    try:
        assert transport.send(data(), ctx()).outcome == "table"
    finally:
        transport.close()
    assert len(adapter.response.cookies) == 0


# --------------------------------------------------------------------------
# A declared length is honoured or the reply is refused
# --------------------------------------------------------------------------


class _Socket:
    """What ``http.client`` reads a response from: a socket whose file holds
    the whole message."""

    def __init__(self, message):
        self.message = message

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self.message)


def real_response(headers, body, status=200):
    """A real ``http.client`` response over ``body``, wrapped by the
    installed ``urllib3`` as its connection pool wraps one (on 1.26 by
    ``from_httplib``, which leaves the length unchecked; on 2 with its own
    check of the length)."""
    head = [f"HTTP/1.1 {status} OK".encode()] + [f"{n}: {v}".encode("latin-1") for n, v in headers]
    response = http.client.HTTPResponse(_Socket(b"\r\n".join(head) + b"\r\n\r\n" + body), method="GET")
    response.begin()
    if hasattr(urllib3.HTTPResponse, "from_httplib"):  # urllib3 1.26
        return urllib3.HTTPResponse.from_httplib(response, preload_content=False, decode_content=False)
    pairs = urllib3.HTTPHeaderDict()
    for name, value in response.msg.items():
        pairs.add(name, value)
    return urllib3.HTTPResponse(body=response, headers=pairs, status=response.status, version=response.version,
                                reason=response.reason, preload_content=False, decode_content=False,
                                original_response=response, enforce_content_length=True)


class RealServing(requests.adapters.BaseAdapter):
    """An adapter answering each send with a new :func:`real_response`."""

    def __init__(self, headers, body):
        super().__init__()
        self.headers, self.body = list(headers), body

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        return requests.adapters.HTTPAdapter.build_response(self, request, real_response(self.headers, self.body))

    def close(self):
        pass


#: A complete-looking table of 40 bytes.
FORTY = b'[["NAME","state"],["Rhode Islan","44"]]'.ljust(40)
assert len(FORTY) == 40


def declared(form, n):
    """The ``Content-Length`` headers that declare ``n`` in one written form."""
    return {
        "plain": [("Content-Length", str(n))],
        "padded-to-19-digits": [("Content-Length", str(n).rjust(19, "0"))],
        "repeated-in-one-header": [("Content-Length", f"{n}, {n}")],
        "two-equal-headers": [("Content-Length", str(n)), ("Content-Length", str(n))],
        "4000-leading-zeros": [("Content-Length", "0" * 4000 + str(n))],
        "surrounding-space": [("Content-Length", f"  {n} ")],
    }[form]


FORMS = ["plain", "padded-to-19-digits", "repeated-in-one-header", "two-equal-headers", "4000-leading-zeros", "surrounding-space"]


def _send_through(adapter, **kw):
    transport = serve(adapter)
    try:
        return transport.send(data(), ctx(**kw))
    finally:
        transport.close()


@pytest.mark.parametrize("form", FORMS)
def test_a_body_short_of_its_declared_length_is_cut_short_whatever_form_the_length_takes(form):
    """Over a real ``http.client`` response wrapped by the installed
    ``urllib3``: 40 bytes where 42 were declared is never a table."""
    reply = _send_through(RealServing(declared(form, 42), FORTY))
    assert reply.table is None and reply.failure.kind == "connection_error", reply
    assert "ended before" in reply.failure.reason


@pytest.mark.parametrize("form", FORMS)
def test_a_body_that_matches_its_declared_length_is_read_whole_whatever_form_the_length_takes(form):
    assert _send_through(RealServing(declared(form, 40), FORTY)).outcome == "table"


def _beyond_int(n):
    """``n`` after 5,000 zeros: more digits than ``int`` reads as a number."""
    return [("Content-Length", "0" * 5000 + str(n))]


def test_the_transport_reads_a_declared_length_of_any_number_of_digits_itself():
    assert http_module._content_length(200, tuple(_beyond_int(40))) == "40"
    assert _send_through(Headed(dict(_beyond_int(40)), FORTY)).outcome == "table"
    short = _send_through(Headed(dict(_beyond_int(42)), FORTY))
    assert short.table is None and short.failure.kind == "connection_error" and "ended before" in short.failure.reason


@pytest.mark.parametrize("n", [40, 42])
def test_a_length_the_standard_library_cannot_read_never_gives_a_wrong_table(n):
    """``http.client`` reads the length first. Some versions go on without
    it, and the transport checks it; others raise, and there is no reply.
    Either way: the whole table, or one failure that may be retried."""
    reply = _send_through(RealServing(_beyond_int(n), FORTY))
    if reply.outcome == "table":
        assert n == len(FORTY) and tuple(reply.table.rows) == (("Rhode Islan", "44"),)
    else:
        assert reply.outcome == "retryable" and reply.table is None
        assert reply.failure.kind == "connection_error" and reply.failure.retryable


@pytest.mark.parametrize("value", ["abc", "-40", "+40", "", "40,", "4 0", "40.0", "0x28", "40, , 40"])
def test_a_declared_length_that_is_not_a_length_is_refused_before_the_body_is_read(value):
    reply = _send_through(RealServing([("Content-Length", value)], FORTY))
    assert reply.table is None and reply.outcome == "retryable" and reply.failure.kind == "connection_error"
    assert "declared length" in reply.failure.reason, reply.failure.reason


class Headed(requests.adapters.BaseAdapter):
    """An adapter whose response carries exactly ``headers`` (as a mapping,
    which may hold what ``urllib3`` would refuse to build) over a body."""

    def __init__(self, headers, body):
        super().__init__()
        self.headers, self.body = headers, body
        self.bodies = []

    def send(self, request, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response.headers = requests.structures.CaseInsensitiveDict(self.headers)
        response.raw = Wire(self.body)
        self.bodies.append(response.raw)
        return response

    def close(self):
        pass


@pytest.mark.parametrize("value", ["40, 41", "41, 40", "40, 40, 39"])
def test_declared_lengths_that_disagree_are_refused_and_the_body_is_not_read(value):
    adapter = Headed({"Content-Length": value}, FORTY)
    reply = _send_through(adapter)
    assert reply.table is None and reply.outcome == "retryable" and "declared length" in reply.failure.reason
    assert adapter.bodies[0].reads == 0


def test_the_length_is_compared_without_reading_its_digits_as_a_number(monkeypatch):
    """Digits beyond any whole number the interpreter will read from text
    are still compared, never converted."""
    assert http_module._content_length(200, (("Content-Length", "0" * 10_000 + "40"),)) == "40"
    assert http_module._content_length(200, (("Content-Length", "9" * 10_000),)) == "9" * 10_000
    assert http_module._content_length(200, (("Content-Length", "000"),)) == "0"
    assert http_module._content_length(200, (("Content-Length", "1, 01"),)) == "1"
    assert http_module._content_length(204, (("Content-Length", "abc"),)) is None
    assert http_module._content_length(200, (("Transfer-Encoding", "chunked"), ("Content-Length", "abc"))) is None
    assert http_module._content_length(200, ()) is None
    huge = _send_through(Headed({"Content-Length": "9" * 10_000}, FORTY))
    assert huge.table is None and "ended before" in huge.failure.reason


def _gzipped(payload):
    return gzip.compress(payload, mtime=0)


class OldServing(requests.adapters.BaseAdapter):
    """An adapter whose ``urllib3`` response is shaped as 1.26's
    (:class:`OldRaw`: read through the response under it), with headers."""

    def __init__(self, headers, body):
        super().__init__()
        self.headers, self.body = list(headers), body

    def send(self, request, **kwargs):
        raw = OldRaw(body=Wire(self.body, piece=7), headers=self.headers, status=200, preload_content=False, decode_content=False)
        return requests.adapters.HTTPAdapter.build_response(self, request, raw)

    def close(self):
        pass


@pytest.mark.parametrize("reader", ["urllib3-unchecked", "older-urllib3", "real-response"])
def test_a_compressed_body_short_of_its_declared_length_is_cut_short_on_every_reader(reader):
    """The bytes counted are those off the wire, before decompression: a
    compressed body whose every byte decodes, but which is shorter than
    declared, was cut short."""
    wire = _gzipped(FORTY)
    headers = [("Content-Encoding", "gzip"), ("Content-Length", str(len(wire) + 2))]
    adapter = {"urllib3-unchecked": lambda: Serving(200, headers, lambda: Wire(wire, piece=5), enforce=False),
               "older-urllib3": lambda: OldServing(headers, wire),
               "real-response": lambda: RealServing(headers, wire)}[reader]()
    reply = _send_through(adapter)
    assert reply.table is None and "ended before" in reply.failure.reason, reply
    exact = [("Content-Encoding", "gzip"), ("Content-Length", str(len(wire)))]
    whole = {"urllib3-unchecked": lambda: Serving(200, exact, lambda: Wire(wire, piece=5), enforce=False),
             "older-urllib3": lambda: OldServing(exact, wire), "real-response": lambda: RealServing(exact, wire)}[reader]()
    assert _send_through(whole).outcome == "table"


# --------------------------------------------------------------------------
# Every socket timeout is bounded by what is left of the deadline
# --------------------------------------------------------------------------


def test_connecting_and_waiting_for_headers_are_bounded_by_what_is_left_of_the_deadline(monkeypatch):
    clock = VirtualClock()
    adapter = FakeCensusAdapter(answering(200, [], TABLE))
    transport = serve(adapter, clock=clock)
    merge = requests.Session.merge_environment_settings

    def slow(self, *args):
        clock.advance(2.0)
        return merge(self, *args)

    try:
        transport.send(data(), ctx(timeout=30.0, deadline=40.0))
        transport.send(data(), ctx(timeout=30.0, deadline=5.0))
        monkeypatch.setattr(requests.Session, "merge_environment_settings", slow)
        transport.send(data(), ctx(timeout=30.0, deadline=5.0))
    finally:
        transport.close()
    assert [s.timeout for s in adapter.seen()] == [(10.0, 30.0), (5.0, 5.0), (3.0, 3.0)]


class Sock:
    """A socket that records each timeout it is given; its own is 30
    seconds. ``refuse``: ``settimeout`` raises; ``mute``: it has no
    ``gettimeout``; ``refuse_back``: it refuses only its own timeout."""

    def __init__(self, *, refuse=False, mute=False, refuse_back=False):
        self.timeouts = []
        self.refuse, self.refuse_back = refuse, refuse_back
        if mute:
            self.gettimeout = None

    def gettimeout(self):
        return 30.0

    def settimeout(self, value):
        if self.refuse or (self.refuse_back and value == 30.0):
            raise OSError("bad file descriptor")
        self.timeouts.append(value)


class SocketConnection(Connection):
    def __init__(self, sock=None):
        super().__init__()
        if sock is not None:
            self.sock = sock


def _socket_adapter(connection, body, clock, *, pool=None):
    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            raw = urllib3.HTTPResponse(body=Wire(body, piece=10, clock=clock, step=0.1), headers=[], status=200,
                                       preload_content=False, decode_content=False, connection=connection, pool=pool)
            return requests.adapters.HTTPAdapter.build_response(self, request, raw)

        def close(self):
            pass

    return Adapter()


def test_each_read_of_the_body_is_bounded_by_what_is_left_of_the_deadline():
    """Each byte arrives inside the no-bytes timeout; the socket's timeout
    before each read is the lesser of that timeout and what is left, and
    the socket's own timeout is given back afterwards."""
    clock = VirtualClock()
    connection = SocketConnection(Sock())
    transport = serve(_socket_adapter(connection, FORTY, clock), clock=clock)
    try:
        reply = transport.send(data(), ctx(timeout=2.0, deadline=3.5))
        whole = transport.send(data(), ctx(timeout=2.0, deadline=100.0))
    finally:
        transport.close()
    assert "deadline" in reply.failure.reason and whole.outcome == "table"
    assert connection.sock.timeouts == pytest.approx([2.0, 2.0, 1.5, 0.5, 30.0] + [2.0] * 5 + [30.0])
    assert transport.unbounded_reads == 0


@pytest.mark.parametrize("case", ["no-connection", "no-socket", "no-gettimeout", "settimeout-raises"])
def test_a_read_that_cannot_be_bounded_goes_on_and_is_counted(case):
    clock = VirtualClock()
    sock = {"no-gettimeout": Sock(mute=True), "settimeout-raises": Sock(refuse=True)}.get(case)
    connection = None if case == "no-connection" else SocketConnection(sock)
    transport = serve(_socket_adapter(connection, FORTY, clock), clock=clock)
    try:
        reply = transport.send(data(), ctx(timeout=30.0, deadline=100.0))
    finally:
        transport.close()
    assert reply.outcome == "table"
    assert transport.unbounded_reads == 5  # four reads of ten bytes, and the read that found the end
    if sock is not None:
        assert sock.timeouts == []


def test_a_socket_that_will_not_take_its_own_timeout_back_is_closed_not_reused():
    clock = VirtualClock()
    pool = Pool()
    connection = SocketConnection(Sock(refuse_back=True))
    transport = serve(_socket_adapter(connection, FORTY, clock, pool=pool), clock=clock)
    try:
        assert transport.send(data(), ctx(timeout=20.0, deadline=100.0)).outcome == "table"
    finally:
        transport.close()
    assert connection.sock.timeouts == [20.0] * 5 and transport.unbounded_reads == 0
    assert connection.closed and all(closed for _, closed in pool.returned), pool.returned


def test_a_socket_that_times_out_because_the_deadline_was_near_is_reported_as_the_deadline():
    clock = VirtualClock()

    class Late(io.RawIOBase):
        def readable(self):
            return True

        def read1(self, n=-1):
            clock.advance(5.0)
            raise TimeoutError("timed out")

        read = read1

    adapter = Serving(200, [], Late)
    transport = serve(adapter, clock=clock)
    try:
        reply = transport.send(data(), ctx(timeout=30.0, deadline=4.0))
    finally:
        transport.close()
    assert "deadline" in reply.failure.reason


def chunked(*pieces):
    return b"".join(f"{len(p):x}\r\n".encode() + p + b"\r\n" for p in pieces)


@pytest.mark.parametrize("ending", ["whole", "no-last-blank-line"])
def test_a_zero_chunk_then_the_end_of_the_connection_is_accepted(ending):
    """A chunked body whose zero-length chunk is followed by the end of the
    connection, without the last blank line, is accepted by the standard
    library, and so by the transport: pinned, so that a change in either
    shows here."""
    tail = b"0\r\n\r\n" if ending == "whole" else b"0\r\n"
    adapter = RealServing([("Transfer-Encoding", "chunked")], chunked(FORTY[:25], FORTY[25:]) + tail)
    assert _send_through(adapter).outcome == "table"


def test_a_chunked_body_without_its_zero_chunk_is_cut_short():
    adapter = RealServing([("Transfer-Encoding", "chunked")], chunked(FORTY[:25], FORTY[25:]))
    reply = _send_through(adapter)
    assert reply.table is None and reply.failure.kind == "connection_error"


# --------------------------------------------------------------------------
# Interruption is noticed inside decompression, at every step
# --------------------------------------------------------------------------


class Counting:
    """``zlib`` as the transport uses it, counting each step of
    decompression and calling ``on_step(steps)`` after each."""

    MAX_WBITS = zlib.MAX_WBITS
    error = zlib.error

    def __init__(self, on_step=lambda steps: None):
        self.steps = 0
        self.on_step = on_step

    def decompressobj(self, *args):
        return _CountingObject(zlib.decompressobj(*args), self)


class _CountingObject:
    def __init__(self, obj, counter):
        self._obj, self._counter = obj, counter

    def decompress(self, data, max_length=0):
        out = self._obj.decompress(data, max_length)
        self._counter.steps += 1
        self._counter.on_step(self._counter.steps)
        return out

    def __getattr__(self, name):
        return getattr(self._obj, name)


def _empty_members(n):
    return _gzipped(b"") * n


#: A thousand empty gzip members, then the table.
EMPTY_MEMBERS = _empty_members(1000) + _gzipped(TABLE)
#: The same, encoded a second time.
DOUBLE = _gzipped(EMPTY_MEMBERS)


@pytest.mark.parametrize("body,encoding", [(EMPTY_MEMBERS, "gzip"), (DOUBLE, "gzip, gzip")], ids=["empty-members", "double"])
@pytest.mark.parametrize("how", ["cancel", "close", "deadline"])
def test_an_interruption_is_noticed_within_a_step_of_decompression(how, body, encoding, monkeypatch):
    assert len(body) < CHUNK  # one read: only the decoder's own steps can notice
    clock = VirtualClock()
    holder = {}

    class Token:
        cancelled = False

    token = Token()

    def interrupt(steps):
        if steps == 4:
            if how == "cancel":
                token.cancelled = True
            elif how == "close":
                holder["transport"].close()
            else:
                clock.advance(100.0)

    counter = Counting(interrupt)
    monkeypatch.setattr(http_module, "zlib", counter)
    adapter = Serving(200, [("Content-Encoding", encoding)], lambda: Wire(body))
    transport = holder["transport"] = serve(adapter, clock=clock)
    try:
        reply = transport.send(data(), ctx(timeout=10.0, deadline=50.0, cancel=token))
    finally:
        transport.close()
    assert reply.table is None and {"cancel": "cancelled", "close": "closed", "deadline": "deadline"}[how] in reply.failure.reason
    assert counter.steps <= 6, counter.steps


def test_a_body_of_more_gzip_members_than_any_reply_holds_is_refused():
    limit = http_module.MAX_GZIP_MEMBERS
    over = _empty_members(limit) + _gzipped(TABLE)
    reply = _send_through(Serving(200, [("Content-Encoding", "gzip")], lambda: Wire(over)))
    assert reply.table is None and reply.outcome == "retryable" and "members" in reply.failure.reason
    within = _empty_members(limit - 1) + _gzipped(TABLE)
    assert _send_through(Serving(200, [("Content-Encoding", "gzip")], lambda: Wire(within))).outcome == "table"
