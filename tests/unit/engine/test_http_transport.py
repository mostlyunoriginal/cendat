"""The HTTP transport, driven through ``requests`` to the fake services in
memory (:mod:`cendat.testing.http`); no socket is opened (the unit suite's
guard is on for every test here).

The request that reaches the adapter is the evidence: its URL, its
headers, the settings it was sent with, and what is absent from it. The
tests are grouped by what the transport guarantees: requests built, not
passed in (1); the origin checked on the prepared request and redirects
never followed (2); the key only on data requests to the data API (3);
the key revealed only to the transport, at the send (4); nothing of
``requests`` crossing back (5); a reply that repeats a key refused (6); no
cookies (7); the request log (8); text that leaves redacted (9); the
limits (10). Then the classification table row by row, the recorded
replies, a seeded property test, throttling, concurrency and closing.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import random
import ssl
import threading
import time
import tracemalloc
import zlib
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest
import requests
import urllib3
import urllib3.util.ssl_match_hostname

import cendat.engine.http as http_module
from cendat.contracts import EngineSettings, ProductRef, Reply, Request, TigerQuery, TransportPolicyError
from cendat.contracts.transport import HostThrottle, SendContext, request_url
from cendat.engine import Credential, HttpTransport
from cendat.engine.clock import VirtualClock
from cendat.engine.http import CHUNK, HEALTHY_TO_RAISE, REQUEST_LOGGER, USER_AGENT
from cendat.engine.replies import decode_reply
from cendat.testing import TEST_KEY, FakeCensusAPI, HttpResponse, World
from cendat.testing.http import FakeCensusAdapter, NetworkFault, http_transport

ACS = ProductRef(dataset="acs/acs5", vintage=2023)
KEY = Credential(TEST_KEY)
OTHER = Credential("fedcba9876543210fedcba9876543210")
RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "recorded"
WAIT = 10.0


def data(codes=("44",), *, level="state", get=("NAME",), in_=()):
    return Request(endpoint="data", product=ACS, get=get, for_=(level, codes), in_=in_)


def requests_of_every_kind():
    tiger = dict(service="tigerWMS_ACS2023", layer=82, filters=(("STATE", ("44",)),), order_by="GEOID", page_size=10)
    return [
        data(),
        Request(endpoint="catalog"),
        Request(endpoint="geography", product=ACS),
        Request(endpoint="variables", product=ACS),
        Request(endpoint="groups", product=ACS),
        Request(endpoint="group", product=ACS, group="B01001"),
        Request(endpoint="tiger_services"),
        Request(endpoint="tiger_layers", tiger=TigerQuery(service="tigerWMS_ACS2023")),
        Request(endpoint="tiger_count", tiger=TigerQuery(**tiger)),
        Request(endpoint="tiger_query", tiger=TigerQuery(**tiger)),
    ]


def ctx(**kw):
    kw.setdefault("credential", KEY)
    return SendContext(**kw)


def answering(status=200, headers=(), body=b""):
    """A service that answers every request with one response."""
    response = HttpResponse(status, tuple(headers), body)
    return lambda request: response


def sent_keys(seen):
    return [s.url.count("key=") for s in seen]


def reply_texts(reply):
    """Every text a reply carries that is the library's own writing."""
    return [reply.failure.reason] if reply.failure is not None else []


def check_plain(reply):
    """A reply is the library's own value: nothing of ``requests`` in it."""
    assert isinstance(reply, Reply)
    for name in ("outcome", "status", "table", "document", "failure", "bytes", "seconds", "retry_after"):
        value = getattr(reply, name)
        assert not type(value).__module__.startswith(("requests", "urllib3")), name
    for text in reply_texts(reply):
        for word in ("requests", "urllib3", "Error", "Exception", "Timeout", "http://", "https://", "census.gov", "key="):
            assert word not in text, (word, text)
        assert not KEY.occurs_in(text)


@pytest.fixture
def pair():
    transport, adapter = http_transport()
    yield transport, adapter
    transport.close()
    assert all(s.verify is not False and s.verify is not None for s in adapter.seen()), "verification was off in a send"


# --------------------------------------------------------------------------
# 1. Requests are built, not passed in
# --------------------------------------------------------------------------


@pytest.mark.parametrize("request_", requests_of_every_kind(), ids=lambda r: r.endpoint)
def test_g1_the_url_sent_is_the_template_of_the_request(request_, pair):
    transport, adapter = pair
    reply = transport.send(request_, ctx())
    (seen,) = adapter.seen()
    expected = request_url(request_) + (f"&key={TEST_KEY}" if request_.endpoint == "data" else "")
    assert seen.url == expected and seen.method == "GET"
    assert reply.outcome in ("table", "document", "final", "empty")


@pytest.mark.parametrize("thing", ["https://api.census.gov/data/2023/acs/acs5?get=NAME&for=state:*", {"endpoint": "data"}, None,
                                   ("data", ACS)])
def test_g1_anything_but_a_request_is_a_policy_error_and_nothing_is_sent(thing, pair):
    transport, adapter = pair
    with pytest.raises(TransportPolicyError):
        transport.send(thing, ctx())
    assert adapter.seen() == ()


def test_g1_a_request_cannot_name_a_key_or_a_url():
    with pytest.raises(TransportPolicyError):
        Request(endpoint="data", product=ACS, get=("key",), for_=("state", ("44",)))
    with pytest.raises(TransportPolicyError):
        Request(endpoint="https://example.org/")


# --------------------------------------------------------------------------
# 2. The origin is checked on the prepared request; no redirect is followed
# --------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://api.census.gov/data/2023/acs/acs5?get=NAME&for=state:44",
    "https://api.census.gov:8443/data/2023/acs/acs5?get=NAME&for=state:44",
    "https://api.census.gov.example.org/data/2023/acs/acs5?get=NAME&for=state:44",
    "https://user@api.census.gov/data/2023/acs/acs5?get=NAME&for=state:44",
    "https://tigerweb.geo.census.gov/data/2023/acs/acs5?get=NAME&for=state:44",
    "https://API.census.gov/data/2023/acs/acs5?get=NAME&for=state:44",
    "https://api.census.gov/data/2023/acs/acs5?get=NAME&for=state:4 4",
    "https://api.census.gov:443/data/2023/acs/acs5?get=NAME&for=state:44",
    "https://api.census.gov:99999/data/2023/acs/acs5?get=NAME&for=state:44",
])
def test_g2_a_prepared_request_off_its_origin_is_refused_before_a_byte_leaves(url, pair, monkeypatch):
    transport, adapter = pair
    monkeypatch.setattr(http_module, "request_url", lambda request: url)
    with pytest.raises(TransportPolicyError) as raised:
        transport.send(data(), ctx())
    assert adapter.seen() == ()
    assert TEST_KEY not in str(raised.value) and "census" not in str(raised.value)
    assert raised.value.__context__ is None and raised.value.__cause__ is None


def test_g2_a_tiger_request_goes_to_tigerweb_and_a_data_request_to_the_api(pair, monkeypatch):
    transport, adapter = pair
    tiger = Request(endpoint="tiger_services")
    monkeypatch.setattr(http_module, "request_url", lambda request: "https://api.census.gov/data.json")
    with pytest.raises(TransportPolicyError):
        transport.send(tiger, ctx())
    assert adapter.seen() == ()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_g2_a_redirect_is_never_followed(status):
    transport, adapter = http_transport(answering(status, [("Location", "https://api.census.gov/data/elsewhere")], b"x" * 100))
    try:
        reply = transport.send(data(), ctx())
        assert reply.outcome == "final" and reply.failure.kind == "redirect" and reply.status == status
        assert len(adapter.seen()) == 1
    finally:
        transport.close()


def test_g2_the_redirect_to_the_key_page_is_the_key_refused_and_not_followed():
    transport, adapter = http_transport(answering(302, [("Location", "https://api.census.gov/data/invalid_key.html")]))
    try:
        reply = transport.send(data(), ctx())
        assert reply.outcome == "key_refused" and reply.failure.kind == "invalid_key"
        assert len(adapter.seen()) == 1
    finally:
        transport.close()


def test_g2_no_session_machinery_that_follows_redirects_is_ever_entered(monkeypatch):
    """The transport hands the prepared request to the adapter itself: a
    send through ``Session.send`` or ``Session.request`` (where
    ``allow_redirects`` lives), or the session's redirect resolver, fails
    this test, whatever the response."""

    def refuse(*args, **kwargs):
        raise AssertionError(f"session machinery entered (allow_redirects={kwargs.get('allow_redirects')!r})")

    for name in ("send", "request", "get", "resolve_redirects", "rebuild_auth", "prepare_request"):
        monkeypatch.setattr(requests.Session, name, refuse)
    world = FakeCensusAPI(World())
    transport, adapter = http_transport(world)
    adapter.add(NetworkFault("redirect", times=1))
    try:
        replies = [transport.send(r, ctx()) for r in requests_of_every_kind()]
        assert replies[0].failure.kind == "redirect"
        assert all(r.outcome in ("table", "document", "final", "empty") for r in replies)
        assert len(adapter.seen()) == len(replies)
    finally:
        transport.close()


def test_g2_the_source_never_turns_verification_off_or_follows_redirects():
    source = Path(http_module.__file__).read_text(encoding="utf-8")
    code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    assert "verify=False" not in code and "allow_redirects=True" not in code
    assert "session.send(" not in code and "session.request(" not in code and "requests.get(" not in code


# --------------------------------------------------------------------------
# 3. The key goes only to data requests to the data API
# --------------------------------------------------------------------------


def test_g3_the_key_is_on_data_requests_only_and_never_in_a_header(pair):
    transport, adapter = pair
    for request_ in requests_of_every_kind():
        transport.send(request_, ctx(held=(KEY, OTHER)))
    seen = adapter.seen()
    assert sent_keys(seen) == [1] + [0] * (len(seen) - 1)
    assert seen[0].url.endswith(f"&key={TEST_KEY}")
    for s in seen:
        assert not any(KEY.occurs_in(f"{n}: {v}") or OTHER.occurs_in(f"{n}: {v}") for n, v in s.headers)
        assert not OTHER.occurs_in(s.url)
    assert all(not KEY.occurs_in(s.url) for s in seen[1:])
    assert {s.url.split("/")[2] for s in seen if "tigerweb" in s.url} == {"tigerweb.geo.census.gov"}


def test_g3_a_data_request_without_a_credential_goes_without_a_key(pair):
    transport, adapter = pair
    reply = transport.send(data(), SendContext())
    assert "key=" not in adapter.seen()[0].url
    assert reply.outcome == "key_refused"  # the fake service's missing-key answer


# --------------------------------------------------------------------------
# 4. The key is revealed to the transport only, when a data request is sent
# --------------------------------------------------------------------------


def test_g4_the_key_is_read_once_per_data_send_and_never_for_another(pair, monkeypatch):
    transport, adapter = pair
    reads = []
    reveal = Credential.reveal

    def counted(self):
        reads.append(self)
        return reveal(self)

    monkeypatch.setattr(Credential, "reveal", counted)
    for request_ in requests_of_every_kind()[1:]:
        transport.send(request_, ctx())
    assert reads == []
    transport.send(data(), ctx())
    assert reads == [KEY]


def test_g4_a_context_never_holds_the_key_as_text():
    with pytest.raises(ValueError):
        SendContext(credential=TEST_KEY)
    with pytest.raises(ValueError):
        SendContext(held=(TEST_KEY,))
    assert TEST_KEY not in repr(ctx()) and TEST_KEY not in repr(KEY)


# --------------------------------------------------------------------------
# 5. Nothing from requests crosses the boundary
# --------------------------------------------------------------------------

NO_REPLY_FAULTS = [
    (NetworkFault("refused"), "connection_error"),
    (NetworkFault("connect_timeout"), "connection_error"),
    (NetworkFault("read_timeout"), "connection_error"),
    (NetworkFault("read_timeout", after=5), "connection_error"),
    (NetworkFault("cut_short", after=5), "connection_error"),
    (NetworkFault("cut_short", after=0), "connection_error"),
    (NetworkFault("expanding", size=8 * 1024 * 1024), "reply_too_large"),
    (NetworkFault("answer", response=HttpResponse(200, (("Content-Encoding", "gzip"),), b"[[\"NAME\"]]")), "connection_error"),
]


@pytest.mark.parametrize("fault, kind", NO_REPLY_FAULTS, ids=lambda v: v.kind if isinstance(v, NetworkFault) else v)
def test_g5_every_network_fault_is_a_reply_never_an_exception(fault, kind):
    transport, adapter = http_transport(chunk_size=4)
    adapter.add(fault)
    try:
        reply = transport.send(data(("44", "10")), ctx(max_reply_bytes=1024 * 1024))
        check_plain(reply)
        assert reply.failure is not None and reply.failure.kind == kind, reply
        assert reply.status is None
        assert reply.outcome == ("final" if kind == "reply_too_large" else "retryable")
    finally:
        transport.close()


class Exploding(requests.adapters.BaseAdapter):
    """An adapter that raises what it is given."""

    def __init__(self, exc):
        super().__init__()
        self.exc = exc

    def send(self, *args, **kwargs):
        raise self.exc

    def close(self):
        pass


@pytest.mark.parametrize("exc", [
    requests.exceptions.SSLError("certificate verify failed for https://api.census.gov/?key=" + TEST_KEY),
    requests.exceptions.ProxyError("proxy https://api.census.gov said no"),
    requests.exceptions.ConnectionError("Max retries exceeded with url: /data?key=" + TEST_KEY),
    requests.exceptions.ChunkedEncodingError("broken"),
    requests.exceptions.ReadTimeout("read timed out"),
    TimeoutError("timed out"),
    OSError("network unreachable"),
    RuntimeError("an adapter's own bug at https://api.census.gov/?key=" + TEST_KEY),
], ids=lambda e: type(e).__name__)
def test_g5_an_exception_of_any_kind_while_sending_is_a_newly_worded_failure(exc):
    transport = HttpTransport(adapter=lambda origin: Exploding(exc))
    try:
        reply = transport.send(data(), ctx())
        check_plain(reply)
        assert reply.outcome == "retryable" and reply.failure.kind == "connection_error"
    finally:
        transport.close()


def test_g5_the_reasons_are_distinct_and_say_what_happened():
    reasons = {}
    for exc in (requests.exceptions.ConnectTimeout("x"), requests.exceptions.SSLError("x"), requests.exceptions.ProxyError("x"),
                requests.exceptions.ReadTimeout("x"), requests.exceptions.ConnectionError("x"), ValueError("x")):
        transport = HttpTransport(adapter=lambda origin, exc=exc: Exploding(exc))
        reasons[type(exc).__name__] = transport.send(data(), ctx()).failure.reason
        transport.close()
    assert len(set(reasons.values())) == len(reasons)
    assert "in time" in reasons["ConnectTimeout"] and "secure connection" in reasons["SSLError"]


# --------------------------------------------------------------------------
# A certificate that cannot be verified is final, and says so
# --------------------------------------------------------------------------


def _verify_failed():
    return ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed "
                                           "certificate in certificate chain")


def _wrapped(inner):
    """``inner`` as ``urllib3`` and ``requests`` hand it on (both supported
    versions): a ``MaxRetryError`` whose reason is ``urllib3``'s
    ``SSLError`` of it, inside ``requests``' ``SSLError``."""
    reason = urllib3.exceptions.SSLError(inner)
    return requests.exceptions.SSLError(urllib3.exceptions.MaxRetryError(None, "/data?key=" + TEST_KEY, reason=reason))


CERTIFICATE_FAILURES = [
    _wrapped(_verify_failed()),
    _wrapped(urllib3.util.ssl_match_hostname.CertificateError("hostname 'api.census.gov' doesn't match 'proxy.corp'")),
    requests.exceptions.ProxyError(urllib3.exceptions.MaxRetryError(
        None, "/", reason=urllib3.exceptions.ProxyError("Unable to connect to proxy", urllib3.exceptions.SSLError(_verify_failed())))),
]
OTHER_TLS_TROUBLE = [
    _wrapped(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")),
    _wrapped(ssl.SSLZeroReturnError(6, "TLS/SSL connection has been closed")),
    _wrapped(ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")),
    requests.exceptions.SSLError("handshake failed"),
]


@pytest.mark.parametrize("exc", CERTIFICATE_FAILURES, ids=["untrusted", "wrong-host", "through-a-proxy"])
def test_a_certificate_that_cannot_be_verified_is_a_final_failure_that_says_why(exc):
    transport = HttpTransport(adapter=lambda origin: Exploding(exc))
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    check_plain(reply)
    assert reply.outcome == "final" and reply.failure.kind == "certificate_unverified" and not reply.failure.retryable
    reason = reply.failure.reason
    assert "certificate could not be verified" in reason and "never turns" in reason and "inspects encrypted traffic" in reason
    assert "CERTIFICATE_VERIFY_FAILED" not in reason and "proxy.corp" not in reason


@pytest.mark.parametrize("exc", OTHER_TLS_TROUBLE, ids=["eof", "closed", "wrong-version", "bare"])
def test_other_trouble_with_the_secure_connection_stays_retryable(exc):
    transport = HttpTransport(adapter=lambda origin: Exploding(exc))
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    check_plain(reply)
    assert reply.outcome == "retryable" and reply.failure.kind == "connection_error"
    assert "secure connection" in reply.failure.reason


@pytest.mark.parametrize("inner, kind", [(_verify_failed, "certificate_unverified"),
                                         (lambda: ssl.SSLEOFError(8, "EOF occurred in violation of protocol"), "connection_error")],
                         ids=["verify-failed", "handshake-cut"])
def test_the_installed_requests_and_urllib3_wrap_tls_errors_as_the_transport_reads_them(inner, kind, monkeypatch):
    """The real ``HTTPAdapter`` and connection pool of the installed versions,
    with the step that would open the connection replaced by one that raises
    what ``ssl`` raises there: the wrapping is the libraries' own, and no
    socket is opened."""

    def handshake(self, *args, **kwargs):
        raise inner()

    monkeypatch.setattr(urllib3.connectionpool.HTTPConnectionPool, "_make_request", handshake)
    transport = HttpTransport()
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    assert reply.failure.kind == kind and reply.outcome == ("final" if kind == "certificate_unverified" else "retryable")


# --------------------------------------------------------------------------
# 6. A reply that repeats a key is refused
# --------------------------------------------------------------------------

ECHOES = [
    json.dumps([["NAME", "state"], [f"Echo {TEST_KEY}", "44"]]).encode(),
    json.dumps([["NAME", "state"], [f"Echo {TEST_KEY.upper()}", "44"]]).encode(),
    json.dumps([["NAME", "state"], [quote(f"key={TEST_KEY}"), "44"]]).encode(),
    json.dumps([["NAME", "state"], ["".join(f"\\u{ord(c):04x}" for c in TEST_KEY), "44"]]).encode().replace(b"\\\\", b"\\"),
    f"<html><title>Error</title>{TEST_KEY}</html>".encode(),
]


@pytest.mark.parametrize("encoding", [None, "gzip", "deflate"])
@pytest.mark.parametrize("body", ECHOES, ids=["plain", "upper", "percent", "json-escaped", "html"])
def test_g6_a_reply_that_repeats_the_key_is_refused_after_decompression(body, encoding):
    transport, adapter = http_transport(answering(200, [("Content-Type", "application/json")], body), encoding=encoding)
    try:
        reply = transport.send(data(), ctx())
        assert reply.outcome == "final" and reply.failure.kind == "credential_echo"
        assert reply.table is None and reply.document is None
    finally:
        transport.close()


def test_g6_a_key_held_by_another_run_and_a_key_in_a_header_are_found(pair):
    transport, adapter = pair
    body = json.dumps([["NAME", "state"], [f"x {OTHER.reveal()}", "44"]]).encode()
    transport2, _ = http_transport(answering(200, [], body))
    try:
        assert transport2.send(data(), ctx(held=(KEY, OTHER))).failure.kind == "credential_echo"
        assert transport2.send(data(), ctx(held=lambda: (OTHER,))).failure.kind == "credential_echo"
    finally:
        transport2.close()
    transport3, _ = http_transport(answering(200, [("X-Echo", TEST_KEY)], b'[["NAME"],["a"]]'))
    try:
        assert transport3.send(data(), ctx()).failure.kind == "credential_echo"
    finally:
        transport3.close()


def test_g6_a_metadata_reply_is_searched_for_the_key_too():
    transport, _ = http_transport(answering(200, [], json.dumps({"fips": [{"name": TEST_KEY}]}).encode()))
    try:
        assert transport.send(Request(endpoint="geography", product=ACS), ctx()).failure.kind == "credential_echo"
    finally:
        transport.close()


# --------------------------------------------------------------------------
# 7. No cookies
# --------------------------------------------------------------------------


def test_g7_a_cookie_set_by_a_reply_is_never_sent(pair):
    transport, adapter = pair
    adapter.add(NetworkFault("set_cookie", times=2))
    first = transport.send(data(), ctx())
    assert first.outcome == "table"
    transport.send(Request(endpoint="geography", product=ACS), ctx())
    transport.send(data(), ctx())
    transport.send(Request(endpoint="tiger_services"), ctx())
    for s in adapter.seen():
        assert not any(n.lower() == "cookie" for n, _ in s.headers), s
    for session in transport._sessions.values():
        assert len(session.cookies) == 0


def test_g7_the_two_origins_have_separate_sessions(pair):
    transport, adapter = pair
    transport.send(data(), ctx())
    transport.send(Request(endpoint="tiger_services"), ctx())
    sessions = transport._sessions
    assert set(sessions) == {"https://api.census.gov", "https://tigerweb.geo.census.gov"}
    a, b = sessions.values()
    assert a is not b and a.cookies is not b.cookies


def test_g7_a_jar_that_is_given_a_cookie_keeps_none(pair):
    transport, _ = pair
    transport.send(data(), ctx())
    jar = next(iter(transport._sessions.values())).cookies
    jar.set_cookie(requests.cookies.create_cookie("a", "b", domain=".census.gov"))
    response = requests.Response()
    response.url = "https://api.census.gov/x"
    prepared = requests.Request("GET", "https://api.census.gov/x").prepare()
    requests.cookies.get_cookie_header(jar, prepared)
    assert jar._policy.set_ok(None, None) is False and jar._policy.return_ok(None, None) is False


# --------------------------------------------------------------------------
# 8. The request log
# --------------------------------------------------------------------------


class Logging:
    """A service that logs the request line as ``urllib3`` does, on the
    logger it uses, while the send is in progress."""

    def __init__(self, api=None):
        self.api = api or FakeCensusAPI(World())

    def __call__(self, request):
        logger = logging.getLogger(REQUEST_LOGGER)
        path = request.url.split("api.census.gov", 1)[-1]
        logger.debug('%s://%s:%s "%s %s %s" %s %s', "https", "api.census.gov", 443, "GET", path, "HTTP/1.1", 200, 10)
        logger.debug("Starting new HTTPS connection (1): api.census.gov:443 for " + request.url)
        logger.debug("request %(url)s", {"url": quote(request.url, safe="")})
        return self.api(request)


def test_g8_the_request_log_never_holds_the_key(caplog):
    """More in ``test_http_request_log.py``: every logger of the libraries,
    exception and stack text, every form of the key, several transports."""
    caplog.set_level(logging.DEBUG, logger="urllib3")
    service = Logging()
    transport, _ = http_transport(service)
    try:
        reply = transport.send(data(), ctx())
        assert reply.outcome == "table"
        records = [r for r in caplog.records if r.name == REQUEST_LOGGER]
        assert len(records) == 3
        for record in records:
            text = record.getMessage()
            assert TEST_KEY not in text and not KEY.occurs_in(text), text
        assert "[redacted]" in records[0].getMessage() and "[redacted]" in records[2].getMessage()
    finally:
        transport.close()


# --------------------------------------------------------------------------
# 9. Text that leaves the transport is the library's own
# --------------------------------------------------------------------------


@pytest.mark.parametrize("fault", [f for f, _ in NO_REPLY_FAULTS] + [NetworkFault("redirect", location=f"https://x.org/?key={TEST_KEY}")],
                         ids=lambda f: f.kind)
def test_g9_no_failure_reason_repeats_the_key_the_url_or_the_service(fault):
    transport, adapter = http_transport(chunk_size=4)
    adapter.add(fault)
    try:
        reply = transport.send(data(("44", "10")), ctx(max_reply_bytes=1024 * 1024))
        assert reply.failure is not None
        check_plain(reply)
    finally:
        transport.close()


# --------------------------------------------------------------------------
# 10. Limits
# --------------------------------------------------------------------------


def test_g10_the_timeouts_and_settings_reach_the_adapter(pair):
    transport, adapter = pair
    transport.send(data(), ctx(timeout=7.0, deadline=60.0))
    transport.send(data(), ctx(timeout=30.0, deadline=60.0))
    first, second = adapter.seen()
    assert first.timeout == (7.0, 7.0) and second.timeout == (10.0, 30.0)
    assert first.stream is True and first.verify is True and first.proxies == {} and first.cert is None


def test_g10_the_user_agent_names_the_package_and_its_version_only(pair):
    transport, adapter = pair
    transport.send(data(), ctx())
    headers = dict(adapter.seen()[0].headers)
    assert headers["User-Agent"] == USER_AGENT
    name, _, version = USER_AGENT.partition("/")
    assert name == "cendat" and version and " " not in USER_AGENT and "@" not in USER_AGENT
    assert set(headers) == {"User-Agent", "Accept", "Accept-Encoding"}


def test_g10_the_environment_certificate_bundle_is_used_and_verification_is_never_off(pair, monkeypatch):
    transport, adapter = pair
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/ssl/a-bundle.pem")
    transport.send(data(), ctx())
    monkeypatch.delenv("REQUESTS_CA_BUNDLE")
    monkeypatch.setenv("CURL_CA_BUNDLE", "")
    transport.send(data(), ctx())
    monkeypatch.setattr(requests.Session, "merge_environment_settings",
                        lambda self, url, proxies, stream, verify, cert: {"verify": False, "proxies": {}, "stream": True, "cert": None})
    transport.send(data(), ctx())
    assert [s.verify for s in adapter.seen()] == ["/etc/ssl/a-bundle.pem", True, True]


def _no_proxy_list_removed(monkeypatch):
    """Remove the no-proxy list under both spellings. On Windows the names of
    environment variables are not case-sensitive, so the two spellings are one
    variable and the second removal finds nothing: it must not raise."""
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)


class _CaseInsensitiveEnviron(dict):
    """An environment whose names fold case, as on Windows."""

    def __setitem__(self, name, value):
        super().__setitem__(name.upper(), value)

    def __getitem__(self, name):
        return super().__getitem__(name.upper())

    def __delitem__(self, name):
        super().__delitem__(name.upper())

    def __contains__(self, name):
        return super().__contains__(name.upper())

    def get(self, name, default=None):
        return super().get(name.upper(), default)


def test_g10_the_no_proxy_list_is_removed_where_names_fold_case(monkeypatch):
    environ = _CaseInsensitiveEnviron()
    monkeypatch.setattr(os, "environ", environ)
    monkeypatch.setenv("NO_PROXY", "api.census.gov")  # what the autouse fixture does, under both spellings
    monkeypatch.setenv("no_proxy", "api.census.gov")
    assert len(environ) == 1
    monkeypatch.setattr(requests.utils, "proxy_bypass", lambda host: False)  # the system's own lookup is not the test's
    monkeypatch.delenv("NO_PROXY")
    with pytest.raises(KeyError):  # deleting each spelling in turn fails where they are one variable
        monkeypatch.delenv("no_proxy")
    monkeypatch.setenv("NO_PROXY", "api.census.gov")
    _no_proxy_list_removed(monkeypatch)
    assert "NO_PROXY" not in environ and "no_proxy" not in environ and len(environ) == 0
    assert not requests.utils.should_bypass_proxies("https://api.census.gov/data", no_proxy=None)  # what requests sees
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:3128")
    assert requests.utils.get_environ_proxies("https://api.census.gov/data").get("https") == "http://proxy.invalid:3128"


def test_g10_an_environment_proxy_is_honoured(pair, monkeypatch):
    transport, adapter = pair
    _no_proxy_list_removed(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setattr(requests.utils, "proxy_bypass", lambda host: False)  # the system's own lookup is not the test's
    transport.send(data(), ctx())
    assert adapter.seen()[0].proxies.get("https") == "http://proxy.invalid:3128"


def test_g10_the_ceiling_holds_against_a_body_that_expands():
    transport, adapter = http_transport()
    adapter.add(NetworkFault("expanding", size=256 * 1024 * 1024))
    ceiling = 1024 * 1024
    from cendat.testing.http import _expanding

    _expanding(256 * 1024 * 1024)  # made before the measure: the service's work, not the client's
    try:
        tracemalloc.start()
        reply = transport.send(data(), ctx(max_reply_bytes=ceiling))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        transport.close()
    assert reply.failure.kind == "reply_too_large" and reply.outcome == "final"
    assert ceiling < reply.bytes <= ceiling + CHUNK
    assert peak < 3 * ceiling + 4 * CHUNK + 2 * 1024 * 1024, peak


@pytest.mark.parametrize("encoding", [None, "gzip", "deflate"])
def test_g10_a_reply_at_the_ceiling_passes_and_one_byte_more_does_not(encoding):
    body = json.dumps([["NAME", "state"]] + [[f"Place {i}", f"{i:02d}"] for i in range(2000)]).encode()
    transport, _ = http_transport(answering(200, [], body), encoding=encoding, chunk_size=1000)
    try:
        assert transport.send(data(), ctx(max_reply_bytes=len(body))).outcome == "table"
        over = transport.send(data(), ctx(max_reply_bytes=len(body) - 1))
        assert over.failure.kind == "reply_too_large"
    finally:
        transport.close()


class Stepping:
    """A clock that moves ``step`` seconds each time it is read."""

    def __init__(self, step):
        self.step = step
        self.now = 0.0

    def monotonic(self):
        self.now += self.step
        return self.now


def test_g10_the_hard_deadline_ends_a_slow_body_between_chunks():
    body = json.dumps([["NAME", "state"]] + [[f"P{i}", "44"] for i in range(500)]).encode()
    service = answering(200, [], body)
    adapter = FakeCensusAdapter(service, chunk_size=64)
    transport = HttpTransport(clock=Stepping(1.0), adapter=lambda origin: adapter)
    try:
        reply = transport.send(data(), ctx(timeout=5.0, deadline=10.0))
        assert reply.failure.kind == "connection_error" and "deadline" in reply.failure.reason
        assert 0 < reply.bytes < len(body)
    finally:
        transport.close()


class Flipping:
    """A cancel token that turns cancelled after ``after`` looks."""

    def __init__(self, after):
        self.after = after
        self.looks = 0

    @property
    def cancelled(self):
        self.looks += 1
        return self.looks > self.after


def test_g10_a_cancel_is_honoured_before_the_send_and_between_chunks():
    body = json.dumps([["NAME", "state"]] + [[f"P{i}", "44"] for i in range(500)]).encode()
    adapter = FakeCensusAdapter(answering(200, [], body), chunk_size=64)
    transport = HttpTransport(adapter=lambda origin: adapter)
    try:
        before = transport.send(data(), ctx(cancel=Flipping(0)))
        assert before.failure.kind == "connection_error" and "cancelled" in before.failure.reason and adapter.seen() == ()
        during = transport.send(data(), ctx(cancel=Flipping(3)))
        assert during.failure.kind == "connection_error" and "cancelled" in during.failure.reason
        assert len(adapter.seen()) == 1
    finally:
        transport.close()


def test_g10_the_pools_are_sized_from_the_engine_settings():
    sized = HttpTransport.from_settings(EngineSettings(max_in_flight=48, connect_timeout=4.0))
    default = HttpTransport()
    try:
        adapter = sized._session("https://api.census.gov").get_adapter("https://api.census.gov/data.json")
        assert adapter._pool_maxsize == 48 and sized._connect_timeout == 4.0 and sized.throttle_limit("api.census.gov") == 48
        plain = default._session("https://api.census.gov").get_adapter("https://api.census.gov/data.json")
        assert plain._pool_maxsize == requests.adapters.DEFAULT_POOLSIZE
        assert default.throttle_limit("api.census.gov") == EngineSettings().max_in_flight
        assert adapter.max_retries.total == 0 and plain.max_retries.total == 0
    finally:
        sized.close()
        default.close()


@pytest.mark.parametrize("bad", [dict(max_in_flight=0), dict(max_in_flight=True), dict(connect_timeout=0),
                                 dict(connect_timeout=float("nan")), dict(adapter="x")])
def test_g10_the_settings_are_checked(bad):
    with pytest.raises((ValueError, TypeError)):
        HttpTransport(**bad)
    with pytest.raises(TypeError):
        HttpTransport.from_settings({"max_in_flight": 4})


# --------------------------------------------------------------------------
# The classification table, row by row, through real responses
# --------------------------------------------------------------------------

LONG = Request(endpoint="data", product=ACS, get=tuple(f"B01001_{i:03d}E" for i in range(1, 50)),
               for_=("county", tuple(f"{i:03d}" for i in range(1, 999, 2))), in_=(("state", ("44",)),))
TABLE = b'[["NAME","state"],["Rhode Island","44"]]'
JSON = [("Content-Type", "application/json")]


def date_in(seconds, base):
    return format_datetime(base + timedelta(seconds=seconds), usegmt=True)


BASE = datetime(2027, 1, 1, tzinfo=timezone.utc)

ROWS = [
    # 3: a held key in the reply
    ("echo", data(), 200, JSON, TABLE.replace(b"Rhode Island", TEST_KEY.encode()), "final", "credential_echo", None),
    # 4: the API's invalid-key answer, three ways
    ("key-redirect", data(), 302, [("Location", "https://api.census.gov/data/missing_key.html")], b"", "key_refused",
     "invalid_key", None),
    ("key-header", data(), 200, [("x-datawebapi-keyerror", "1")] + JSON, TABLE, "key_refused", "invalid_key", None),
    ("key-page", data(), 200, [("Content-Type", "text/html")], b"<html><head><title>Invalid Key</title></head></html>",
     "key_refused", "invalid_key", None),
    # 5: any other 3xx
    ("redirect", data(), 301, [("Location", "https://api.census.gov/elsewhere")], b"", "final", "redirect", None),
    ("not-modified", data(), 304, [], b"", "final", "redirect", None),
    # 6: too long for the service
    ("414-batched", data(("44", "10")), 414, [], b"", "too_long", "http_error", None),
    ("400-html-long", LONG, 400, [("Content-Type", "text/html")], b"<html>Bad Request</html>", "too_long", "http_error", None),
    ("520-long", LONG, 520, [], b"", "too_long", "server_error", None),
    ("414-single", data(("44",)), 414, [], b"", "final", "unexpected_status", None),
    # 7: a failure trying again may cure, and the wait asked for
    ("429", data(), 429, [("Retry-After", "7")], b"", "retryable", "server_error", 7.0),
    ("503-date", data(), 503, [("Retry-After", date_in(30, BASE)), ("Date", format_datetime(BASE, usegmt=True))], b"",
     "retryable", "server_error", 30.0),
    ("503-past-date", data(), 503, [("Retry-After", date_in(-30, BASE)), ("Date", format_datetime(BASE, usegmt=True))], b"",
     "retryable", "server_error", 0.0),
    ("503-long-wait", data(), 503, [("Retry-After", "100000")], b"", "retryable", "server_error", 120.0),
    ("503-garbage-wait", data(), 503, [("Retry-After", "soon")], b"", "retryable", "server_error", None),
    ("500", data(), 500, [], b"", "retryable", "server_error", None),
    ("502", data(), 502, [], b"", "retryable", "server_error", None),
    ("504", data(), 504, [], b"", "retryable", "server_error", None),
    ("520", data(), 520, [], b"", "retryable", "server_error", None),
    ("524", data(), 524, [], b"", "retryable", "server_error", None),
    # 8: no content
    ("204", data(), 204, [], b"", "empty", None, None),
    # 9: the API's error object on 200
    ("error-object", data(), 200, JSON, b'{"error": "unknown variable"}', "final", "error_object", None),
    ("tiger-error", Request(endpoint="tiger_services"), 200, JSON, b'{"error": {"code": 400}}', "final", "error_object", None),
    # 10: the expected JSON
    ("table", data(), 200, JSON, TABLE, "table", None, None),
    ("header-only", data(), 200, JSON, b'[["NAME","state"]]', "table", None, None),
    ("document", Request(endpoint="geography", product=ACS), 200, JSON, b'{"fips": []}', "document", None, None),
    # 11: not the expected JSON
    ("html-200", data(), 200, [("Content-Type", "text/html")], b"<html>Down</html>", "retryable", "malformed_reply", None),
    ("not-json", data(), 200, JSON, b"[[", "retryable", "malformed_reply", None),
    ("document-for-table", data(), 200, JSON, b'{"a": 1}', "retryable", "malformed_reply", None),
    # 12: 400 or 404 with the API's error text
    ("400-text", data(), 400, [("Content-Type", "text/plain")], b"error: unknown variable 'X'", "final", "error_object", None),
    ("404-text", data(), 404, [], b"error: no such dataset", "final", "error_object", None),
    # 13: any other status
    ("404-html", data(), 404, [("Content-Type", "text/html")], b"<html>404</html>", "final", "unexpected_status", None),
    ("418", data(), 418, [], b"", "final", "unexpected_status", None),
    ("599", data(), 599, [], b"", "final", "unexpected_status", None),
]


@pytest.mark.parametrize("encoding", [None, "gzip"])
@pytest.mark.parametrize("name, request_, status, headers, body, outcome, kind, wait", ROWS, ids=[r[0] for r in ROWS])
def test_the_classification_table_through_real_responses(name, request_, status, headers, body, outcome, kind, wait, encoding):
    clock = VirtualClock(epoch=BASE)
    adapter = FakeCensusAdapter(answering(status, headers, body), encoding=encoding)
    transport = HttpTransport(clock=clock, adapter=lambda origin: adapter)
    try:
        reply = transport.send(request_, ctx())
    finally:
        transport.close()
    check_plain(reply)
    assert reply.outcome == outcome, reply
    assert (reply.failure.kind if reply.failure else None) == kind
    assert reply.retry_after == wait
    assert reply.status == status
    assert reply.bytes == len(body)


@pytest.mark.parametrize("fault", ["refused", "read_timeout", "cut_short"])
def test_the_classification_table_first_row_no_reply(fault):
    transport, adapter = http_transport()
    adapter.add(NetworkFault(fault, after=3 if fault != "refused" else None))
    try:
        reply = transport.send(data(), ctx())
        assert reply.outcome == "retryable" and reply.failure.kind == "connection_error" and reply.retry_after is None
    finally:
        transport.close()


def test_the_classification_table_second_row_comes_before_an_echo():
    body = json.dumps([["NAME"], [TEST_KEY]] + [["x" * 50]] * 100).encode()
    transport, _ = http_transport(answering(200, [], body))
    try:
        assert transport.send(data(), ctx(max_reply_bytes=100)).failure.kind == "reply_too_large"
    finally:
        transport.close()


# --------------------------------------------------------------------------
# The recorded replies
# --------------------------------------------------------------------------


def recordings():
    return sorted(RECORDED.glob("*.json"))


def recording_body(recording):
    body = recording["body"]
    return body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")


def recording_request(recording):
    url = recording["url"]
    if url.startswith("https://api.census.gov/data/") and not url.endswith((".json", ".html")):
        return data(("44", "10"))
    if url.startswith("https://tigerweb"):
        return Request(endpoint="tiger_services")
    return Request(endpoint="geography", product=ACS)


@pytest.mark.parametrize("encoding", [None, "gzip", "deflate"])
@pytest.mark.parametrize("path", recordings(), ids=lambda p: p.stem)
def test_every_recorded_reply_decodes_through_the_adapter_as_it_does_directly(path, encoding):
    recording = json.loads(path.read_text(encoding="utf-8"))
    headers = list((recording.get("headers") or {}).items())
    body = recording_body(recording)
    request_ = recording_request(recording)
    transport, _ = http_transport(answering(recording["status"], headers, body), clock=VirtualClock(), encoding=encoding,
                                  chunk_size=777)
    try:
        reply = transport.send(request_, ctx())
    finally:
        transport.close()
    full = request_url(request_) + (f"&key={TEST_KEY}" if request_.keyed else "")
    direct = decode_reply(status=recording["status"], headers=headers, body=body,
                          expects="table" if request_.endpoint == "data" else "document", credentials=(KEY,),
                          url_bytes=len(full), batched=request_.endpoint == "data")
    assert reply == direct


# --------------------------------------------------------------------------
# A seeded property test
# --------------------------------------------------------------------------

HEADER_MIX = [
    ("Content-Type", "application/json"), ("Content-Type", "text/html"), ("Retry-After", "3"), ("Retry-After", "soon"),
    ("Retry-After", "Wed, 21 Oct 2015 07:28:00 GMT"), ("Set-Cookie", "a=b"), ("Location", "https://x.invalid/"),
    ("Content-Encoding", "br"), ("Content-Encoding", "identity"), ("X-Thing", "\u00e9"), ("Date", "garbage"),
]


def test_property_mangled_recorded_replies_never_raise_or_leak():
    rng = random.Random(20261221)
    paths = recordings()
    for _ in range(250):
        recording = json.loads(rng.choice(paths).read_text(encoding="utf-8"))
        body = recording_body(recording)
        status = rng.choice([recording["status"], 200, 200, 204, 302, 400, 429, 500, 503, rng.randint(100, 999)])
        if rng.random() < 0.3:
            body = body[: rng.randint(0, len(body))]
        if rng.random() < 0.2:
            at = rng.randint(0, len(body))
            body = body[:at] + rng.choice([TEST_KEY.encode(), quote(TEST_KEY).encode(), b"\xff\xfe", b"\x00"]) + body[at:]
        headers = list((recording.get("headers") or {}).items()) + rng.sample(HEADER_MIX, rng.randint(0, 4))
        claimed = rng.random() < 0.1
        if claimed:
            headers.append(("Content-Encoding", rng.choice(["gzip", "deflate", "gzip, deflate"])))
        encoding = None if claimed else rng.choice([None, "gzip", "deflate"])
        fault = rng.choice([None, None, None, "cut_short", "read_timeout", "redirect", "set_cookie"])
        transport, adapter = http_transport(answering(status, headers, body), encoding=encoding, chunk_size=rng.randint(1, 4096))
        if fault is not None:
            adapter.add(NetworkFault(fault, after=rng.randint(0, max(0, len(body) - 1)) if fault in ("cut_short", "read_timeout")
                                     else None))
        try:
            reply = transport.send(recording_request(recording), ctx(max_reply_bytes=rng.choice([64, 4096, 1 << 20])))
        finally:
            transport.close()
        check_plain(reply)
        if reply.table is not None:
            assert not any(KEY.occurs_in(c or "") for row in reply.table.rows for c in row)
        if reply.document is not None:
            assert not KEY.occurs_in(json.dumps(reply.document, default=list))


# --------------------------------------------------------------------------
# Throttling
# --------------------------------------------------------------------------


def throttled(statuses):
    """A service answering each request with the next status, rows on 200."""
    queue = list(statuses)
    lock = threading.Lock()

    def service(request):
        with lock:
            status = queue.pop(0) if queue else 200
        return HttpResponse(status, (), TABLE if status == 200 else b"")

    return service


def test_the_limit_halves_on_429_and_503_and_climbs_back_after_twenty_healthy_replies():
    transport, _ = http_transport(throttled([503, 429, 503, 503, 503, 503, 503]), max_in_flight=16)
    changes = []
    transport.on_throttle(lambda *change: changes.append(change))
    try:
        for _ in range(7):
            transport.send(data(), ctx())
        assert [c[1] for c in changes] == [8, 4, 2, 1]
        assert transport.throttle_limit("api.census.gov") == 1
        for _ in range(HEALTHY_TO_RAISE * 2):
            transport.send(data(), ctx())
        assert changes[4:] == [("api.census.gov", 2, "recovered"), ("api.census.gov", 3, "recovered")]
        assert changes[0] == ("api.census.gov", 8, "throttled")
        assert transport.throttle_limit("tigerweb.geo.census.gov") == 16
    finally:
        transport.close()


def test_a_failed_reply_without_a_status_and_a_server_error_do_not_count_as_healthy():
    transport, adapter = http_transport(throttled([503] + [500] * 30), max_in_flight=4)
    changes = []
    transport.on_throttle(lambda *c: changes.append(c))
    try:
        for _ in range(31):
            transport.send(data(), ctx())
        adapter.add(NetworkFault("refused", times=30))
        for _ in range(30):
            transport.send(data(), ctx())
        assert changes == [("api.census.gov", 2, "throttled")]
    finally:
        transport.close()


def test_a_callback_that_raises_or_is_removed_changes_nothing():
    transport, _ = http_transport(throttled([503, 503]), max_in_flight=8)
    seen = []

    def broken(*change):
        raise RuntimeError("a broken front end")

    transport.on_throttle(broken)
    remove = transport.on_throttle(lambda *c: seen.append(c))
    try:
        assert transport.send(data(), ctx()).outcome == "retryable"
        remove()
        remove()
        transport.send(data(), ctx())
        assert seen == [("api.census.gov", 4, "throttled")] and transport.throttle_limit("api.census.gov") == 2
        with pytest.raises(TypeError):
            transport.on_throttle("not a function")
    finally:
        transport.close()


def test_the_throttle_is_consistent_under_concurrent_replies():
    transport, _ = http_transport(throttled([503] * 64), max_in_flight=64)
    changes = []
    lock = threading.Lock()

    def note(*change):
        with lock:
            changes.append(change)

    transport.on_throttle(note)
    threads = [threading.Thread(target=transport.send, args=(data(), ctx())) for _ in range(64)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(WAIT)
        assert not any(t.is_alive() for t in threads)
        # The callbacks are advisory: each lowering is told once, in whatever
        # order the threads reached them. What the host's limit is now is
        # read from the transport.
        assert len(changes) == 6 and {c[1] for c in changes} == {1, 2, 4, 8, 16, 32}
        assert transport.throttle("api.census.gov") == HostThrottle(limit=1, pause_until=None)
        assert transport.throttle_limit("api.census.gov") == 1
    finally:
        transport.close()


API = "api.census.gov"


def _always(status, headers=(), body=b""):
    response = HttpResponse(status, tuple(headers), body)
    return lambda request: response


def test_the_throttle_of_a_host_is_one_observation_of_its_limit_and_its_pause():
    clock = VirtualClock()
    adapter = FakeCensusAdapter(_always(429, [("Retry-After", "7")]))
    transport = HttpTransport(clock=clock, max_in_flight=2, adapter=lambda origin: adapter)
    changes = []
    transport.on_throttle(lambda *c: changes.append(c))
    try:
        assert transport.throttle(API) == HostThrottle(limit=2, pause_until=None)
        assert transport.send(data(), ctx()).retry_after == 7.0
        assert transport.throttle(API) == HostThrottle(limit=1, pause_until=7.0)
        clock.advance(3.0)
        transport.send(data(), ctx())  # at the floor: the limit stays, the pause moves
        assert transport.throttle(API) == HostThrottle(limit=1, pause_until=10.0)
        assert changes == [(API, 1, "throttled")]
        clock.advance(10.0)
        assert transport.throttle(API) == HostThrottle(limit=1, pause_until=None)  # the pause has passed
        assert transport.throttle("tigerweb.geo.census.gov") == HostThrottle(limit=2, pause_until=None)
    finally:
        transport.close()


def test_a_shorter_wait_never_pulls_a_pause_forward():
    clock = VirtualClock()
    waits = ["60", "5"]
    adapter = FakeCensusAdapter(lambda request: HttpResponse(503, (("Retry-After", waits.pop(0)),), b""))
    transport = HttpTransport(clock=clock, max_in_flight=8, adapter=lambda origin: adapter)
    try:
        transport.send(data(), ctx())
        transport.send(data(), ctx())
        assert transport.throttle(API) == HostThrottle(limit=2, pause_until=60.0)
    finally:
        transport.close()


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("also", ["credential_echo", "key_refused"])
def test_a_throttled_reply_keeps_its_wait_whatever_else_it_is_classified_as(status, also):
    clock = VirtualClock()
    extra = [("X-Note", f"key={TEST_KEY}")] if also == "credential_echo" else [("X-DataWebAPI-KeyError", "1")]
    adapter = FakeCensusAdapter(_always(status, [("Retry-After", "9")] + extra))
    transport = HttpTransport(clock=clock, max_in_flight=8, adapter=lambda origin: adapter)
    try:
        reply = transport.send(data(), ctx())
        assert reply.status == status and (reply.failure.kind if also == "credential_echo" else reply.outcome) == also
        assert transport.throttle(API) == HostThrottle(limit=4, pause_until=9.0)
    finally:
        transport.close()


@pytest.mark.parametrize("headers,outcome", [((("X-Note", f"key={TEST_KEY}"),), "final"),
                                             ((("X-DataWebAPI-KeyError", "1"),), "key_refused"),
                                             ((), "empty")], ids=["echo", "refusal", "plain"])
def test_an_empty_204_goes_through_the_common_decoder(headers, outcome):
    transport, _ = http_transport(_always(204, headers), max_in_flight=8)
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    assert reply.outcome == outcome and reply.status == 204


# --------------------------------------------------------------------------
# Concurrency and closing
# --------------------------------------------------------------------------


def _send_all(transport, n, context_of=lambda i: ctx()):
    replies = [None] * n
    errors = []

    def one(i):
        try:
            replies[i] = transport.send(data((f"{i + 1:02d}",)), context_of(i))
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=one, args=(i,), name=f"test-send-{i}") for i in range(n)]
    for t in threads:
        t.start()
    return threads, replies, errors


def _join(threads):
    for t in threads:
        t.join(WAIT)
    assert not any(t.is_alive() for t in threads), "a send never returned"


def _wait_for(predicate):
    deadline = time.monotonic() + WAIT
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting"
        time.sleep(0.002)


def test_thirty_two_sends_at_once_get_the_right_replies_and_leave_nothing_behind():
    world = World()
    states = sorted({p[0] for p in world.places(ACS, "state")})
    gate = threading.Event()
    transport, adapter = http_transport(FakeCensusAPI(world))
    adapter.add(NetworkFault("gate", gate=gate))
    before = threading.active_count()
    n = 32
    replies = [None] * n
    errors = []

    def one(i):
        try:
            replies[i] = transport.send(data((states[i % len(states)],)), ctx())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    try:
        _wait_for(lambda: len(adapter.seen()) == n)  # every send is inside the adapter at once
    finally:
        gate.set()
    _join(threads)
    assert errors == []
    for i, reply in enumerate(replies):
        assert reply.outcome == "table" and reply.table.rows[0][-1] == states[i % len(states)], (i, reply)
    transport.close()
    assert transport._sessions == {} and adapter.closed.is_set()
    _wait_for(lambda: threading.active_count() <= before)


def test_close_during_sends_makes_each_return_a_failed_reply():
    transport, adapter = http_transport()
    adapter.add(NetworkFault("after_close"))
    threads, replies, errors = _send_all(transport, 32)
    _wait_for(lambda: len(adapter.seen()) == 32)
    transport.close()
    _join(threads)
    assert errors == []
    assert all(r.outcome == "retryable" and r.failure.kind == "connection_error" and "closed" in r.failure.reason for r in replies)
    after = transport.send(data(), ctx())
    assert after.failure.kind == "connection_error" and "closed" in after.failure.reason
    assert len(adapter.seen()) == 32  # nothing was sent after close
    transport.close()  # safe to repeat


def test_close_during_a_body_stops_the_read():
    body = json.dumps([["NAME", "state"]] + [[f"P{i}", "44"] for i in range(500)]).encode()
    holder = {}

    class Closing:
        """A cancel token that closes the transport the first time it is read
        once the request has reached the adapter (while the body is read)."""

        @property
        def cancelled(self):
            if adapter.seen() and not holder["t"].closed:
                holder["t"].close()
            return False

    adapter = FakeCensusAdapter(answering(200, [], body), chunk_size=64)
    holder["t"] = transport = HttpTransport(adapter=lambda origin: adapter)
    reply = transport.send(data(), ctx(cancel=Closing()))
    assert reply.failure.kind == "connection_error" and "closed" in reply.failure.reason
    assert 0 < reply.bytes < len(body)


def test_a_session_is_made_once_per_origin_under_concurrent_first_sends():
    made = []
    lock = threading.Lock()
    adapter = FakeCensusAdapter()

    def factory(origin):
        with lock:
            made.append(origin)
        return adapter

    transport = HttpTransport(adapter=factory)
    threads, replies, errors = _send_all(transport, 16)
    _join(threads)
    transport.close()
    assert errors == [] and made == ["https://api.census.gov"]


# --------------------------------------------------------------------------
# The test kit's adapter itself
# --------------------------------------------------------------------------


def test_the_adapter_serves_a_real_requests_response_in_chunks():
    adapter = FakeCensusAdapter(answering(200, JSON, TABLE * 20), encoding="gzip", chunk_size=5)
    prepared = requests.Request("GET", "https://api.census.gov/data.json").prepare()
    response = adapter.send(prepared, stream=True)
    assert isinstance(response, requests.Response) and response.status_code == 200
    assert response.headers["Content-Encoding"] == "gzip"
    wire = response.raw._fp  # the body as a socket file gives it: what has arrived, or all that was asked for
    first, second = wire.read1(1000), wire.read(10)
    assert len(first) == 5 and len(second) == 10
    rest = response.raw.read(decode_content=False)
    assert gzip.decompress(first + second + rest) == TABLE * 20


def test_the_adapter_checks_its_faults():
    with pytest.raises(ValueError):
        NetworkFault("unplugged")
    with pytest.raises(ValueError):
        NetworkFault("answer")
    with pytest.raises(ValueError):
        FakeCensusAdapter(encoding="br")
    with pytest.raises(TypeError):
        FakeCensusAdapter().add("refused")


def test_a_fault_applies_as_many_times_as_it_says():
    transport, adapter = http_transport()
    adapter.add(NetworkFault("refused", times=2, match=lambda url: "state:44" in url))
    try:
        outcomes = [transport.send(data(), ctx()).outcome for _ in range(3)]
        assert outcomes == ["retryable", "retryable", "table"]
        assert transport.send(data(("10",)), ctx()).outcome == "table"
    finally:
        transport.close()


def test_zlib_deflate_and_raw_deflate_both_decode():
    raw = zlib.compressobj(wbits=-15)
    body = raw.compress(TABLE) + raw.flush()
    transport, _ = http_transport(answering(200, [("Content-Encoding", "deflate")], body))
    try:
        assert transport.send(data(), ctx()).outcome == "table"
    finally:
        transport.close()


# --------------------------------------------------------------------------
# Edges of the client's own code
# --------------------------------------------------------------------------


def _decoded(encoding, body, step):
    from cendat.engine.http import _Decoder

    decoder = _Decoder(encoding)
    out = []
    for i in range(0, len(body), step):
        out += list(decoder.feed(body[i:i + step]))
    out += list(decoder.flush())
    assert all(len(p) <= max(CHUNK, step) for p in out)
    return b"".join(out)


@pytest.mark.parametrize("step", [1, 2, 3, 1000, 10 ** 7])
def test_decompression_in_steps_gives_the_body_whatever_the_reads(step):
    body = (TABLE * 5000)[: 3 * CHUNK + 11]
    raw = zlib.compressobj(wbits=-15)
    member = gzip.compress(body)
    assert _decoded("gzip", member, step) == body
    assert _decoded("x-gzip", member + member, step) == body * 2
    assert _decoded("gzip", member + b"trailing bytes", step) == body
    assert _decoded("deflate", zlib.compress(body), step) == body
    assert _decoded("deflate", zlib.compress(body) + b"after", step) == body
    assert _decoded("deflate", raw.compress(body) + raw.flush(), step) == body
    assert _decoded("gzip, deflate", zlib.compress(gzip.compress(body)), step) == body
    assert _decoded("identity", body, step) == body
    assert _decoded("gzip, identity", member, step) == body
    for refused in ("compress", "br", "gzip, gzip, gzip"):  # not accepted, or more layers than two
        with pytest.raises(http_module._Unaccepted):
            _decoded(refused, body, step)


@pytest.mark.parametrize("encoding, body", [
    ("gzip", gzip.compress(TABLE * 1000)[:-30]),
    ("deflate", zlib.compress(TABLE * 1000)[:40]),
    ("gzip", b"not compressed at all"),
    ("deflate", b"\xff"),
], ids=["gzip-cut", "deflate-cut", "gzip-plain", "deflate-one-byte"])
def test_a_compressed_body_that_stops_early_or_is_not_compressed_is_no_complete_reply(encoding, body):
    from cendat.engine.http import _Undecodable

    for step in (1, 7, 10 ** 6):
        with pytest.raises(_Undecodable):
            _decoded(encoding, body, step)
    transport, _ = http_transport(answering(200, [("Content-Encoding", encoding)], body))
    try:
        reply = transport.send(data(), ctx())
        assert reply.failure.kind == "connection_error" and "compressed" in reply.failure.reason
    finally:
        transport.close()


def test_an_empty_compressed_body_is_an_empty_body():
    transport, _ = http_transport(answering(204, [("Content-Encoding", "gzip")], b""))
    try:
        assert transport.send(data(), ctx()).outcome == "empty"
    finally:
        transport.close()


def test_a_body_that_passes_the_ceiling_in_its_last_step_is_too_large():
    body = b"[" + b" " * (3 * CHUNK) + b"]"
    for ceiling in (len(body) - 1, len(body) - CHUNK // 2, 2 * CHUNK + 1):
        transport, _ = http_transport(answering(200, [], body), encoding="gzip", chunk_size=10 ** 6)
        try:
            assert transport.send(data(), ctx(max_reply_bytes=ceiling)).failure.kind == "reply_too_large"
        finally:
            transport.close()


def test_the_log_filter_redacts_the_printed_text_and_drops_a_record_it_cannot_read(monkeypatch):
    from cendat.engine.credential import Redactor
    from cendat.engine.http import _KeyFilter

    redactor = Redactor()
    release = redactor.hold(KEY)
    log_filter = _KeyFilter(redactor)
    record = logging.LogRecord(REQUEST_LOGGER, logging.DEBUG, __file__, 1, "%s %s %d", (TEST_KEY.encode(), b"plain", 3), None)
    assert log_filter.filter(record)
    assert record.args == () and TEST_KEY not in record.msg and "b'plain' 3" in record.msg
    assert record.getMessage() == record.msg
    record = logging.LogRecord(REQUEST_LOGGER, logging.DEBUG, __file__, 1, "%(a)s", ({"a": TEST_KEY},), None)
    assert log_filter.filter(record) and TEST_KEY not in record.getMessage()
    monkeypatch.setattr(redactor, "snapshot", lambda: (lambda text: 1 / 0))
    record = logging.LogRecord(REQUEST_LOGGER, logging.DEBUG, __file__, 1, f"url {TEST_KEY}", (), None)
    assert log_filter.filter(record) is False
    release()


def test_a_cookie_or_body_on_the_prepared_request_is_refused(pair, monkeypatch):
    transport, adapter = pair
    monkeypatch.setattr(HttpTransport, "_headers", staticmethod(lambda: {"Cookie": "a=b", "User-Agent": USER_AGENT}))
    with pytest.raises(TransportPolicyError):
        transport.send(data(), ctx())
    assert adapter.seen() == ()


def test_a_context_that_is_not_a_send_context_is_a_programming_error(pair):
    transport, adapter = pair
    with pytest.raises(TypeError):
        transport.send(data(), {"credential": KEY})
    assert adapter.seen() == ()


class Odd(requests.adapters.BaseAdapter):
    """An adapter answering with a response the transport must survive."""

    def __init__(self, response):
        super().__init__()
        self.response = response

    def send(self, *args, **kwargs):
        return self.response

    def close(self):
        raise RuntimeError("closing failed")


class BadRaw:
    def read(self, *args, **kwargs):
        return b""

    def close(self):
        raise OSError("already gone")

    def release_conn(self):
        raise OSError("already gone")


def test_odd_responses_and_failing_closes_never_raise():
    nothing = requests.Response()
    nothing.status_code = None
    empty = requests.Response()
    empty.status_code, empty.raw = 204, None
    broken = requests.Response()
    broken.status_code, broken.raw = 200, BadRaw()
    for response, outcome in ((nothing, "retryable"), (empty, "empty"), (broken, "retryable")):
        transport = HttpTransport(adapter=lambda origin, r=response: Odd(r))
        reply = transport.send(data(), ctx())
        check_plain(reply)
        assert reply.outcome == outcome, reply
        transport.close()
        assert transport.closed


class NoDate:
    def monotonic(self):
        return 0.0

    def now(self):
        raise RuntimeError("no calendar")


def test_a_retry_date_without_a_date_header_is_read_against_the_clock_or_the_system(monkeypatch):
    """Read against the transport's clock; against the system's time only for
    a clock that cannot tell the date (here a fixed time, not today's)."""
    import cendat.engine.replies as replies_module

    base = datetime(2031, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
    soon = format_datetime(base + timedelta(seconds=60), usegmt=True)
    monkeypatch.setattr(replies_module, "_system_now", lambda: base + timedelta(seconds=15))
    for clock, wait in ((VirtualClock(epoch=base), 60.0), (VirtualClock(epoch=base.replace(tzinfo=None)), 60.0),
                        (VirtualClock(epoch=base + timedelta(seconds=90)), 0.0), (NoDate(), 45.0)):
        adapter = FakeCensusAdapter(answering(503, [("Retry-After", soon)]))
        transport = HttpTransport(clock=clock, adapter=lambda origin, a=adapter: a)
        try:
            reply = transport.send(data(), ctx())
        finally:
            transport.close()
        assert reply.retry_after == wait, (clock, reply)


def test_a_close_between_taking_the_session_and_sending_sends_nothing(monkeypatch):
    transport, adapter = http_transport()
    merge = requests.Session.merge_environment_settings

    def closing(self, *args):
        transport.close()
        return merge(self, *args)

    monkeypatch.setattr(requests.Session, "merge_environment_settings", closing)
    reply = transport.send(data(), ctx())
    assert reply.failure.kind == "connection_error" and "closed" in reply.failure.reason
    assert adapter.seen() == ()


# --------------------------------------------------------------------------
# What the request carries, checked on the prepared request
# --------------------------------------------------------------------------


def test_no_netrc_lookup_is_ever_made(pair, monkeypatch):
    looked = []

    def lookup(*args, **kwargs):
        looked.append(args)
        raise AssertionError("a .netrc lookup was made")

    monkeypatch.setattr(requests.utils, "get_netrc_auth", lookup)
    monkeypatch.setattr(requests.sessions, "get_netrc_auth", lookup)
    transport, adapter = pair
    replies = [transport.send(r, ctx()) for r in requests_of_every_kind()]
    assert looked == [] and replies[0].outcome == "table" and len(adapter.seen()) == len(replies)


@pytest.mark.parametrize("header", ["Authorization", "Proxy-Authorization", "authorization"])
def test_credentials_in_a_header_of_the_prepared_request_are_refused(pair, monkeypatch, header):
    transport, adapter = pair
    monkeypatch.setattr(HttpTransport, "_headers", staticmethod(lambda: {header: "Basic dXNlcjpwYXNz", "User-Agent": USER_AGENT}))
    with pytest.raises(TransportPolicyError):
        transport.send(data(), ctx())
    assert adapter.seen() == ()


def test_a_body_on_the_prepared_request_is_refused(pair, monkeypatch):
    transport, adapter = pair
    prepare_body = requests.models.PreparedRequest.prepare_body

    def with_body(self, data, files, json=None):
        prepare_body(self, data, files, json)
        self.body = b"x=1"

    monkeypatch.setattr(requests.models.PreparedRequest, "prepare_body", with_body)
    with pytest.raises(TransportPolicyError):
        transport.send(data(), ctx())
    assert adapter.seen() == ()


@pytest.mark.parametrize("headers, kind", [([("X-Echo", f"key={TEST_KEY}")], "credential_echo"),
                                           ([("X-DataWebAPI-KeyError", "1")], "invalid_key")])
def test_a_204_goes_through_the_decoder_like_any_reply(headers, kind):
    transport, _ = http_transport(answering(204, headers, b""))
    try:
        reply = transport.send(data(), ctx())
    finally:
        transport.close()
    assert reply.outcome != "empty" and reply.failure.kind == kind


def test_the_user_agent_is_the_package_name_and_the_version_found():
    # Holds whether or not the package is installed: a source tree run
    # through PYTHONPATH has no distribution metadata and gets "0".
    assert USER_AGENT == f"cendat/{http_module._version()}"


def test_the_version_is_the_installed_distributions_when_there_is_one(monkeypatch):
    asked = []

    def version(name):
        asked.append(name)
        return "9.8.7.dev6"

    monkeypatch.setattr(http_module.metadata, "version", version)
    assert http_module._version() == "9.8.7.dev6"
    assert asked == ["cendat"]


def test_the_version_is_zero_when_no_distribution_is_installed(monkeypatch):
    from importlib import metadata

    def version(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(http_module.metadata, "version", version)
    assert http_module._version() == "0"


def test_an_installed_package_names_its_own_version_in_the_user_agent():
    from importlib import metadata

    try:
        installed = metadata.version("cendat")
    except metadata.PackageNotFoundError:
        pytest.skip("cendat is not installed here (a source tree on PYTHONPATH); the version is '0'")
    assert USER_AGENT == f"cendat/{installed}"
