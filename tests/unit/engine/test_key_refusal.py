"""The service's refusal of a key, which repeats the key it refuses.

Measured against the live service on 2026-12-21: a data request with a key
the service does not know is answered HTTP 302, ``Content-Length: 0``,
``X-DataWebAPI-KeyError: 1``, ``Location:
https://api.census.gov/data/invalid_key.html``, and ``Set-Cookie:
originalReferer=`` followed by the request's own URL, the key included. That
reply is the refused key (``key_refused``), not a reply that repeats a key
(``credential_echo``), and nothing of it is kept. Every other reply that
repeats a key held is still ``credential_echo``.
"""

from __future__ import annotations

import pytest

from cendat.contracts import ProductRef, Request
from cendat.contracts.transport import SendContext, request_url
from cendat.engine import Credential, RunSettings
from cendat.engine.replies import decode_reply
from cendat.testing import TEST_KEY, FakeCensusAPI, HttpRequest, HttpResponse, ReferenceHarness, World
from cendat.testing.http import HttpHarness, http_transport

KEY = Credential(TEST_KEY)
OTHER = "fedcba9876543210fedcba9876543210"
ACS = ProductRef(dataset="acs/acs5", vintage=2023)
DATA = Request(endpoint="data", product=ACS, get=("NAME",), for_=("state", ("44",)))
URL = request_url(DATA) + f"&key={TEST_KEY}"


def refusal(url=URL, page="invalid_key"):
    """The live service's refusal of a key, as measured."""
    return ((("Content-Length", "0"), ("X-DataWebAPI-KeyError", "1"),
             ("Location", f"https://api.census.gov/data/{page}.html"), ("Set-Cookie", f"originalReferer={url}")))


def keeps_nothing(reply):
    text = repr(reply)
    assert TEST_KEY not in text and not KEY.occurs_in(text) and "originalReferer" not in text and "Location" not in text
    assert reply.table is None and reply.document is None and reply.bytes == 0


# 1. the decoder -----------------------------------------------------------------


def test_the_services_refusal_that_repeats_the_key_is_the_refused_key():
    reply = decode_reply(status=302, headers=refusal(), body=b"", expects="table", credentials=(KEY,))
    assert reply.outcome == "key_refused" and reply.failure.kind == "invalid_key" and reply.status == 302
    keeps_nothing(reply)


def test_the_refusal_is_recognised_by_its_header_alone_and_by_its_location_alone():
    header_only = tuple(h for h in refusal() if h[0] != "Location")
    location_only = tuple(h for h in refusal() if h[0] != "X-DataWebAPI-KeyError")
    for headers in (header_only, location_only, refusal(page="missing_key")):
        reply = decode_reply(status=302, headers=headers, body=b"", credentials=(KEY,))
        assert reply.outcome == "key_refused", headers
        keeps_nothing(reply)


# 2. through the HTTP transport ---------------------------------------------------


def test_the_refusal_through_the_http_transport_is_the_refused_key():
    transport, adapter = http_transport(lambda request: HttpResponse(302, refusal(request.url), b""))
    try:
        reply = transport.send(DATA, SendContext(credential=KEY, held=(KEY,)))
    finally:
        transport.close()
    assert adapter.seen()[0].url == URL
    assert reply.outcome == "key_refused" and reply.failure.kind == "invalid_key"
    keeps_nothing(reply)


# The fake services answer as the live service does --------------------------------


def test_the_fake_service_refuses_a_key_it_does_not_know_as_the_live_service_does():
    api = FakeCensusAPI(World(), accepted_keys=(OTHER,))
    refused = api(HttpRequest(URL))
    headers = dict(refused.headers)
    assert refused.status == 302 and refused.body == b""
    assert headers["x-datawebapi-keyerror"] == "1" and headers["Location"] == "https://api.census.gov/data/invalid_key.html"
    assert headers["Set-Cookie"] == f"originalReferer={URL}"
    keyless = api(HttpRequest(request_url(DATA)))
    assert keyless.status == 302 and dict(keyless.headers)["Location"].endswith("/missing_key.html")
    assert dict(keyless.headers)["Set-Cookie"] == f"originalReferer={request_url(DATA)}"
    assert api(HttpRequest(request_url(DATA) + f"&key={OTHER}")).status == 200
    assert FakeCensusAPI(World())(HttpRequest(URL)).status == 200  # by default any key is accepted


# 3. a run with a key the service refuses ------------------------------------------


@pytest.mark.parametrize("make", [ReferenceHarness, HttpHarness], ids=["fake-transport", "http-transport"])
def test_a_run_with_a_refused_key_sends_one_data_request_and_ends_as_refused(make):
    h = make(accepted_keys=(OTHER,))
    try:
        result = h.engine.start(h.query("batches"), settings=RunSettings(max_workers=1)).result(timeout=30)
        data = [x for x in h.sends() if x.kind == "data"]
        assert len(data) == 1 and data[0].keyed and data[0].status == 302
        # The refused request fails as the refused key; the rest of the work
        # is not attempted (no keyed request after a refusal).
        assert {f["kind"] for f in result.failures} == {"invalid_key", "not_attempted"}
        assert not result.complete
        assert TEST_KEY not in repr(result.failures)
    finally:
        h.close()


# 4. controls -----------------------------------------------------------------------


def test_a_redirect_elsewhere_that_repeats_the_key_is_still_an_echo():
    headers = (("Location", "https://api.census.gov/data/elsewhere.html"), ("Set-Cookie", f"originalReferer={URL}"))
    assert decode_reply(status=302, headers=headers, body=b"", credentials=(KEY,)).failure.kind == "credential_echo"
    transport, _ = http_transport(lambda request: HttpResponse(302, headers, b""))
    try:
        assert transport.send(DATA, SendContext(credential=KEY)).failure.kind == "credential_echo"
    finally:
        transport.close()


def test_a_page_titled_invalid_key_that_repeats_the_key_is_still_an_echo():
    page = f"<html><head><title>Invalid Key</title></head><body>{TEST_KEY}</body></html>".encode()
    assert decode_reply(status=200, headers=(), body=page, credentials=(KEY,)).failure.kind == "credential_echo"
    plain = page.replace(TEST_KEY.encode(), b"")
    assert decode_reply(status=200, headers=(), body=plain, credentials=(KEY,)).outcome == "key_refused"


def test_a_refusal_of_a_request_that_carried_no_key_is_unchanged():
    keyless = request_url(DATA)
    reply = decode_reply(status=302, headers=refusal(keyless, "missing_key"), body=b"", credentials=())
    assert reply.outcome == "key_refused" and reply.failure.kind == "invalid_key"
    transport, _ = http_transport(FakeCensusAPI(World()))
    try:
        assert transport.send(DATA, SendContext()).outcome == "key_refused"
    finally:
        transport.close()
