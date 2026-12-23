"""The transport interface: the exact URL of a request and its length with a
key, compared with recorded live requests; what a send comes to, in order;
the context of one send; and what a request refuses as unsafe."""

import json
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from cendat.contracts import (
    ALL,
    FailureInfo,
    ProductRef,
    Reply,
    ReplyTable,
    Request,
    RunSettings,
    TigerQuery,
    TransportPolicyError,
    signature_problems,
)
from cendat.contracts.plan import FAILED_OUTCOMES, REPLY_OUTCOMES
from cendat.contracts.transport import (
    MAX_RETRY_WAIT,
    OVER_LONG_URL,
    UNTHROTTLED,
    Classification,
    HostThrottle,
    SendContext,
    SendFacts,
    Transport,
    cancelled_reply,
    classify,
    encoded_length,
    request_params,
    request_path,
    request_url,
)

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "recorded"
ACS5 = ProductRef(dataset="acs/acs5", vintage=2023)


def _predicate(text):
    name, codes = text.split(":")
    return name, ALL if codes == "*" else tuple(codes.split(","))


def request_of(recording):
    """The request a recorded live call stands for, built from its URL and
    parameters, or None for a page that is not one of ours."""
    url, params = recording["url"], dict(recording["params"])
    parts = urlsplit(url)
    path = parts.path
    if parts.netloc == "api.census.gov":
        if path == "/data.json":
            return Request(endpoint="catalog")
        segments = path.split("/")[2:]
        if segments[-1].endswith(".html"):
            return None
        if len(segments) > 2 and segments[-2] == "groups" and segments[-1].endswith(".json"):
            product = ProductRef(dataset="/".join(segments[1:-2]), vintage=int(segments[0]))
            return Request(endpoint="group", product=product, group=segments[-1][:-5])
        if segments[-1] in ("geography.json", "groups.json", "variables.json"):
            product = ProductRef(dataset="/".join(segments[1:-1]), vintage=int(segments[0]))
            return Request(endpoint=segments[-1][:-5], product=product)
        product = ProductRef(dataset="/".join(segments[1:]), vintage=int(segments[0]))
        in_ = tuple(_predicate(p) for p in params["in"].split(" ")) if "in" in params else ()
        items = params["get"].split(",")
        groups = [g[6:-1] for g in items if g.startswith("group(") and g.endswith(")")]
        get = tuple(g for g in items if not (g.startswith("group(") and g.endswith(")")))
        return Request(endpoint="data", product=product, group=groups[0] if groups else None, get=get,
                       for_=_predicate(params["for"]), in_=in_)
    segments = path.split("/")
    if segments[-1] == "TIGERweb":
        return Request(endpoint="tiger_services")
    service = segments[segments.index("TIGERweb") + 1]
    if segments[-1] == "MapServer":
        return Request(endpoint="tiger_layers", tiger=TigerQuery(service=service))
    layer = int(segments[-2])
    field, codes = params["where"].split(" IN ")
    tiger = TigerQuery(
        service=service,
        layer=layer,
        filters=((field, tuple(c.strip("'") for c in codes.strip("()").split(","))),),
        out_fields=tuple(params["outFields"].split(",")),
        offset=int(params.get("resultOffset", 0)),
        page_size=int(params["resultRecordCount"]) if "resultRecordCount" in params else None,
    )
    return Request(endpoint="tiger_count" if params.get("returnCountOnly") == "true" else "tiger_query", tiger=tiger)


def recordings():
    out = []
    for path in sorted(RECORDED.glob("*.json")):
        with open(path, encoding="utf-8") as f:
            recording = json.load(f)
        if request_of(recording) is not None:
            out.append(pytest.param(recording, id=path.stem[:48]))
    return out


@pytest.mark.parametrize("recording", recordings())
def test_the_url_of_a_request_is_the_url_recorded_live(recording):
    request = request_of(recording)
    url = request_url(request)
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == recording["url"] == request_path(request)
    assert dict(parse_qsl(parts.query, keep_blank_values=True)) == recording["params"]
    assert len(parse_qsl(parts.query)) == len(recording["params"])
    assert "key=" not in url
    assert encoded_length(request, key_length=0) == len(url.encode("ascii"))


def test_enough_recordings_are_compared():
    kinds = {request_of(r.values[0]).endpoint for r in recordings()}
    assert {"catalog", "geography", "groups", "variables", "group", "data", "tiger_services", "tiger_layers", "tiger_count", "tiger_query"} <= kinds


def test_the_encoding_is_fixed():
    r = Request(endpoint="data", product=ACS5, group="B01001", get=("NAME",), for_=("county (or part)", ("001", "0 3")),
                in_=(("state", ("10",)),))
    assert request_url(r) == ("https://api.census.gov/data/2023/acs/acs5?get=group(B01001),NAME"
                              "&for=county%20(or%20part):001,0%203&in=state:10")
    assert request_params(r)[0] == ("get", "group(B01001),NAME")
    t = Request(endpoint="tiger_query", tiger=TigerQuery(service="s", layer=1, filters=(("STATE", ("10", "44")), ("COUNTY", ("001",))),
                                                         order_by="GEOID", offset=10, page_size=5))
    assert request_url(t) == ("https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/s/MapServer/1/query?"
                              "where=STATE%20IN%20(%2710%27,%2744%27)%20AND%20COUNTY%20IN%20(%27001%27)&outFields=*"
                              "&returnGeometry=true&returnCountOnly=false&outSR=4326&f=geojson&timeout=30"
                              "&resultOffset=10&resultRecordCount=5&orderByFields=GEOID")
    assert "where=1%3D1" in request_url(Request(endpoint="tiger_count", tiger=TigerQuery(service="s", layer=1)))
    assert request_url(Request(endpoint="group", product=ACS5, group="B01001")).endswith("/2023/acs/acs5/groups/B01001.json")


def test_the_length_with_a_key_counts_exactly_what_the_key_adds_to_data_requests_only():
    data = Request(endpoint="data", product=ACS5, get=("NAME",), for_=("state", ALL))
    base = len(request_url(data))
    assert encoded_length(data, key_length=40) == base + len("&key=") + 40
    assert encoded_length(data, key_length=0) == base
    assert encoded_length(data, key_length=32) == base + len("&key=") + 32
    meta = Request(endpoint="variables", product=ACS5)
    assert encoded_length(meta, key_length=40) == len(request_url(meta))
    for bad in (-1, 1, 16, 31, 129, 1.5, True, "40"):
        with pytest.raises(ValueError):
            encoded_length(data, key_length=bad)
    with pytest.raises(TypeError):
        request_url("https://api.census.gov/data.json")


# What a send comes to ---------------------------------------------------------


@pytest.mark.parametrize(
    "facts, outcome, kind",
    [
        (SendFacts(error="connection"), "retryable", "connection_error"),
        (SendFacts(error="timeout"), "retryable", "connection_error"),
        (SendFacts(error="deadline"), "retryable", "connection_error"),
        (SendFacts(error="certificate"), "final", "certificate_unverified"),
        (SendFacts(error="too_large"), "final", "reply_too_large"),
        # the key in a reply is refused before anything else is read of it
        (SendFacts(status=200, body="table", echoed_key=True, invalid_key=True), "final", "credential_echo"),
        (SendFacts(status=302, invalid_key=True), "key_refused", "invalid_key"),
        (SendFacts(status=200, body="html", invalid_key=True), "key_refused", "invalid_key"),
        (SendFacts(status=301), "final", "redirect"),
        (SendFacts(status=414, batched=True), "too_long", "http_error"),
        (SendFacts(status=414), "final", "unexpected_status"),
        (SendFacts(status=400, body="html", batched=True, url_bytes=OVER_LONG_URL + 1), "too_long", "http_error"),
        (SendFacts(status=400, body="error_text", batched=True, url_bytes=OVER_LONG_URL + 1), "final", "error_object"),
        (SendFacts(status=400, body="html", batched=True, url_bytes=OVER_LONG_URL), "final", "unexpected_status"),
        # a long batched request answered 400 with anything but an HTML page is not "too long"
        (SendFacts(status=400, body="error_object", batched=True, url_bytes=OVER_LONG_URL + 1), "final", "unexpected_status"),
        (SendFacts(status=400, body="other", batched=True, url_bytes=OVER_LONG_URL + 1), "final", "unexpected_status"),
        (SendFacts(status=400, body="table", batched=True, url_bytes=OVER_LONG_URL + 1), "final", "unexpected_status"),
        (SendFacts(status=400, batched=True, url_bytes=OVER_LONG_URL + 1), "final", "unexpected_status"),
        (SendFacts(status=520, batched=True, url_bytes=OVER_LONG_URL + 1), "too_long", "server_error"),
        (SendFacts(status=520, batched=True, url_bytes=100), "retryable", "server_error"),
        (SendFacts(status=429), "retryable", "server_error"),
        (SendFacts(status=503), "retryable", "server_error"),
        (SendFacts(status=204), "empty", None),
        (SendFacts(status=204, body="table"), "empty", None),
        (SendFacts(status=200, body="error_object"), "final", "error_object"),
        (SendFacts(status=200, body="table"), "table", None),
        (SendFacts(status=200, body="document", expects="document"), "document", None),
        (SendFacts(status=200, body="document"), "retryable", "malformed_reply"),
        (SendFacts(status=200, body="html"), "retryable", "malformed_reply"),
        (SendFacts(status=404, body="error_text"), "final", "error_object"),
        (SendFacts(status=404, body="html"), "final", "unexpected_status"),
        (SendFacts(status=418), "final", "unexpected_status"),
    ],
)
def test_a_send_is_classified_in_order(facts, outcome, kind):
    c = classify(facts)
    assert (c.outcome, c.kind) == (outcome, kind)
    assert c.outcome in REPLY_OUTCOMES and c.failed == (c.outcome in FAILED_OUTCOMES)
    if c.failed:
        reply = Reply(outcome=c.outcome, status=facts.status, failure=c.failure("why"))
        assert reply.failed and reply.failure.retryable == c.retryable
    else:
        assert c.failure("why") is None


def test_a_wait_asked_for_is_kept_only_for_a_retry_and_capped():
    assert classify(SendFacts(status=429, retry_after=5)).retry_after == 5
    assert classify(SendFacts(status=503, retry_after=10_000)).retry_after == MAX_RETRY_WAIT
    assert classify(SendFacts(status=400, body="error_text", retry_after=5)).retry_after is None


@pytest.mark.parametrize(
    "kwargs",
    [{"error": "boom"}, {}, {"status": "200"}, {"status": 200, "body": "json"}, {"status": 200, "expects": "rows"},
     {"status": 200, "url_bytes": -1}, {"status": 429, "retry_after": float("inf")}],
)
def test_send_facts_rules(kwargs):
    with pytest.raises(ValueError):
        SendFacts(**kwargs)
    with pytest.raises(TypeError):
        classify({"status": 200})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"outcome": "key_refused", "failure": FailureInfo(kind="redirect", reason="x")},
        {"outcome": "final", "failure": FailureInfo(kind="invalid_key", reason="x")},
        {"outcome": "retryable", "failure": FailureInfo(kind="server_error", reason="x")},
        {"outcome": "final", "failure": FailureInfo(kind="server_error", reason="x", retryable=True)},
        {"outcome": "too_long", "failure": FailureInfo(kind="http_error", reason="x", retryable=True)},
        {"outcome": "final", "failure": FailureInfo(kind="error_object", reason="x"), "retry_after": 1},
        {"outcome": "table", "table": ReplyTable(header=("a",), rows=()), "retry_after": 1},
    ],
)
def test_a_reply_agrees_with_its_outcome(kwargs):
    with pytest.raises(ValueError):
        Reply(**kwargs)


def test_a_reply_and_its_document_are_immutable():
    reply = Reply(outcome="document", status=200, document={"a": [1, {"b": "c"}]})
    with pytest.raises(AttributeError):
        reply.status = 500
    with pytest.raises(TypeError):
        reply.document["a"] = 2
    assert isinstance(reply.document["a"], tuple)


def test_the_context_of_one_send():
    settings = RunSettings(timeout=12.0, deadline=60.0)

    class Token:
        cancelled = False

    token = Token()
    ctx = SendContext.for_run(settings, credential=None, cancel=token)
    assert (ctx.timeout, ctx.deadline, ctx.max_reply_bytes, ctx.cancelled) == (12.0, 60.0, settings.budgets.reply_bytes, False)
    token.cancelled = True
    assert ctx.cancelled and not SendContext().cancelled
    for kwargs in ({"credential": "0123456789abcdef"}, {"timeout": 0}, {"deadline": 0}, {"deadline": float("inf")},
                   {"max_reply_bytes": 0}, {"cancel": object()}, {"timeout": float("nan")}):
        with pytest.raises(ValueError):
            SendContext(**kwargs)
    # What is left of an attempt's deadline may be shorter than the no-bytes timeout.
    assert SendContext(timeout=10, deadline=5).deadline == 5


def test_a_transport_conforms_by_signature():
    class Good:
        def send(self, request, context):
            return Reply(outcome="empty", status=204)

        def on_throttle(self, callback):
            return lambda: None

        def throttle(self, host):
            return UNTHROTTLED

        def close(self):
            pass

    class Bad:
        def send(self, request, *, credential=None, timeout=30.0):
            return None

        def close(self):
            pass

    assert signature_problems(Good(), Transport) == []
    problems = signature_problems(Bad, Transport)
    assert any(p.startswith("send()") for p in problems) and "on_throttle(): missing" in problems
    assert "throttle(): missing" in problems


def test_the_throttle_of_a_host_is_a_small_frozen_record():
    assert UNTHROTTLED == HostThrottle() == HostThrottle(limit=None, pause_until=None)
    assert HostThrottle(limit=3, pause_until=12.5).limit == 3
    with pytest.raises(Exception):
        UNTHROTTLED.limit = 2
    for kwargs in ({"limit": 0}, {"limit": True}, {"limit": 1.5}, {"pause_until": float("nan")}, {"pause_until": "soon"}):
        with pytest.raises(ValueError):
            HostThrottle(**kwargs)


def test_a_send_cancelled_before_it_is_sent_has_one_reply():
    reply = cancelled_reply()
    assert (reply.outcome, reply.failure.kind, reply.failure.retryable, reply.status) == ("retryable", "connection_error", True, None)
    assert "cancelled" in reply.failure.reason and cancelled_reply(seconds=2.5).seconds == 2.5


# What a request refuses -----------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"service": "key"},
        {"service": "KEY"},
        {"order_by": "key"},
        {"order_by": "Key"},
        {"filters": (("KEY", ("1",)),)},
        {"out_fields": ("GEOID", "key")},
        {"out_fields": "GEOID"},
        {"out_fields": ("GEOID", "GEOID")},
        {"filters": (("STATE", ("1",)), ("STATE", ("2",)))},
    ],
)
def test_no_free_text_field_of_a_boundary_request_may_be_key(kwargs):
    with pytest.raises(TransportPolicyError):
        TigerQuery(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"endpoint": "data", "product": ACS5, "get": ("KEY",), "for_": ("state", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME", "key"), "for_": ("state", ALL)},
        {"endpoint": "data", "product": ACS5, "group": "key", "for_": ("state", ALL)},
        {"endpoint": "group", "product": ACS5, "group": "Key"},
    ],
)
def test_no_name_of_a_data_request_may_be_key(kwargs):
    with pytest.raises(TransportPolicyError):
        Request(**kwargs)


def test_returned_fields_are_kept_and_read_back():
    from cendat.contracts import Plan  # noqa: F401 - the reader is the plan's
    from cendat.contracts._json import Reader
    from cendat.contracts.plan import _read_tiger

    t = TigerQuery(service="s", layer=1, out_fields=["GEOID", "NAME"])
    assert t.out_fields == ("GEOID", "NAME") and t.to_json()["out_fields"] == ["GEOID", "NAME"]
    assert "out_fields" not in TigerQuery(service="s").to_json()
    r = Reader()
    assert r.finish(_read_tiger(r, t.to_json(), ())) == t


def test_classification_values():
    assert Classification(outcome="table").failed is False
