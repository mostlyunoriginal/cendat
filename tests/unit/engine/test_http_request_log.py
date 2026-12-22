"""The key in the logs of the HTTP libraries.

While any transport holds a key for a send, every record written to a
logger of ``urllib3`` or ``requests`` is redacted as it will be printed: its
message and arguments formatted together, its exception text and its stack
text. One filter serves the whole process; it is never removed, and does
nothing while no key is held.

The records here are written by the test itself on the libraries' loggers,
shaped as the libraries write them, while a keyed send is held inside the
adapter; no socket is opened.
"""

from __future__ import annotations

import logging
import threading
from urllib.parse import quote

import pytest

import cendat.engine.http as http_module
from cendat.contracts import ProductRef, Request
from cendat.contracts.transport import SendContext
from cendat.engine import Credential
from cendat.testing import TEST_KEY, FakeCensusAPI, World
from cendat.testing.http import http_transport

ACS = ProductRef(dataset="acs/acs5", vintage=2023)
KEY = Credential(TEST_KEY)
OTHER_TEXT = "fedcba9876543210fedcba9876543210"
OTHER = Credential(OTHER_TEXT)
WAIT = 10.0
URL = f"https://api.census.gov:443/data/2023/acs/acs5?get=NAME&for=state:44&key={TEST_KEY}"


def data(codes=("44",)):
    return Request(endpoint="data", product=ACS, get=("NAME",), for_=("state", codes))


class Capture(logging.Handler):
    """Every record a logger passes on, formatted as a handler prints it."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


@pytest.fixture
def capture():
    """Every logger these tests write to at DEBUG, and a handler on the two
    loggers at the top, which every record reaches."""
    handler = Capture()
    names = ("urllib3", "urllib3.connectionpool", "urllib3.connection", "urllib3.response", "urllib3.util.retry",
             "urllib3.poolmanager", "requests", "requests.packages.urllib3")
    loggers = [logging.getLogger(n) for n in names]
    saved = [(lg.level, lg.propagate) for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.DEBUG)
        lg.propagate = True
    tops = [logging.getLogger("urllib3"), logging.getLogger("requests")]
    for lg in tops:
        lg.addHandler(handler)
    yield handler
    for lg in tops:
        lg.removeHandler(handler)
    for lg, (level, propagate) in zip(loggers, saved):
        lg.setLevel(level)
        lg.propagate = propagate


class Held:
    """A service that, while a keyed send is inside the adapter, runs
    ``write`` (the test's log lines), then answers as the fake services do.
    ``gate``: wait for it before answering."""

    def __init__(self, write=None, gate=None):
        self.api = FakeCensusAPI(World())
        self.write = write
        self.gate = gate
        self.inside = threading.Event()

    def __call__(self, request):
        if self.write is not None:
            self.write(request)
        self.inside.set()
        if self.gate is not None:
            assert self.gate.wait(WAIT)
        return self.api(request)


def keyed_send(write, credential=KEY):
    """One keyed send during which ``write`` logs."""
    transport, _ = http_transport(Held(write))
    try:
        reply = transport.send(data(), SendContext(credential=credential))
    finally:
        transport.close()
    assert reply.outcome == "table"


def no_key_in(lines, *credentials):
    credentials = credentials or (KEY,)
    assert lines, "nothing was logged"
    for line in lines:
        for credential in credentials:
            assert not credential.occurs_in(line), line


# --------------------------------------------------------------------------
# Every logger of the libraries
# --------------------------------------------------------------------------


def test_the_header_warning_of_urllib3_connection_never_holds_the_key(capture):
    """``urllib3.connection`` logs this at WARNING, with the request URL,
    when a server or a proxy sends headers it cannot parse."""
    keyed_send(lambda request: logging.getLogger("urllib3.connection").warning(
        "Failed to parse headers (url=%s): %s", URL, "[MissingHeaderBodySeparatorDefect()], unparsed data: 'x'"))
    no_key_in(capture.lines)
    assert "Failed to parse headers" in capture.lines[0] and "[redacted]" in capture.lines[0]


@pytest.mark.parametrize("name", ["urllib3", "urllib3.connectionpool", "urllib3.connection", "urllib3.response",
                                  "urllib3.util.retry", "urllib3.poolmanager", "requests", "requests.packages.urllib3"])
def test_a_record_on_any_logger_of_the_libraries_never_holds_the_key(name, capture):
    keyed_send(lambda request: logging.getLogger(name).debug("request %s", request.url))
    no_key_in(capture.lines)


def test_every_logger_of_the_libraries_that_exists_carries_the_filter():
    late = logging.getLogger("urllib3.made.after.import")
    late_requests = logging.getLogger("requests.made.after.import")
    keyed_send(lambda request: None)
    manager = logging.Logger.manager
    names = [n for n, lg in list(manager.loggerDict.items()) if isinstance(lg, logging.Logger)
             and (n in ("urllib3", "requests") or n.startswith(("urllib3.", "requests.")))]
    assert "urllib3.connection" in names and "urllib3.connectionpool" in names and late.name in names
    for name in names:
        assert http_module._LOG_FILTER in logging.getLogger(name).filters, name
    assert http_module._LOG_FILTER in late_requests.filters


def test_a_key_split_across_two_arguments_is_redacted(capture):
    half = len(URL) - 20
    keyed_send(lambda request: logging.getLogger("urllib3.connectionpool").debug("%s%s", URL[:half], URL[half:]))
    no_key_in(capture.lines)


def test_a_key_in_a_mapping_argument_and_in_bytes_is_redacted(capture):
    def write(request):
        logging.getLogger("urllib3.connectionpool").debug("request %(url)s", {"url": URL})
        logging.getLogger("urllib3.connectionpool").debug("raw %r %s", URL.encode(), b"plain")

    keyed_send(write)
    no_key_in(capture.lines)
    assert len(capture.lines) == 2


def _raise_with_key():
    raise ConnectionError(f"Max retries exceeded with url: {URL}")


def test_a_key_in_exception_text_is_redacted(capture):
    def write(request):
        try:
            _raise_with_key()
        except ConnectionError:
            logging.getLogger("urllib3.connectionpool").warning("Retrying after a failure", exc_info=True)
            logging.getLogger("urllib3.connectionpool").exception("failed: %s", "see below")

    keyed_send(write)
    no_key_in(capture.lines)
    assert "Traceback" in capture.lines[0] and "ConnectionError" in capture.lines[0]


def test_a_key_in_stack_text_is_redacted(capture):
    def write(request):
        logger = logging.getLogger("urllib3.connectionpool")
        record = logger.makeRecord(logger.name, logging.DEBUG, __file__, 1, "a frame", (), None)
        record.stack_info = f"Stack (most recent call last):\n  url = {URL!r}"
        logger.handle(record)
        record = logger.makeRecord(logger.name, logging.DEBUG, __file__, 1, "cached", (), None)
        record.exc_text = f"Traceback: {URL}"
        logger.handle(record)

    keyed_send(write)
    no_key_in(capture.lines)
    assert len(capture.lines) == 2


def _every_char(key, form):
    return "".join(form(c) for c in key)


FORMS = {
    "percent-every-character": lambda k: _every_char(k, lambda c: f"%{ord(c):02X}"),
    "percent-lower-hex": lambda k: _every_char(k, lambda c: f"%{ord(c):02x}"),
    "upper-case": lambda k: k.upper(),
    "json-escapes": lambda k: _every_char(k, lambda c: f"\\u{ord(c):04x}"),
    "decimal-references": lambda k: _every_char(k, lambda c: f"&#{ord(c)};"),
    "hex-references": lambda k: _every_char(k, lambda c: f"&#x{ord(c):x};"),
    "mixed": lambda k: "".join(c if i % 3 == 0 else (f"%{ord(c):02X}" if i % 3 == 1 else f"&#{ord(c)};") for i, c in enumerate(k)),
    "percent-encoded-url": lambda k: quote(f"key={_every_char(k, lambda c: f'%{ord(c):02X}')}", safe=""),
}


@pytest.mark.parametrize("form", sorted(FORMS))
def test_every_form_the_recogniser_handles_is_redacted(form, capture):
    text = FORMS[form](TEST_KEY)
    assert text != TEST_KEY and KEY.occurs_in(text)
    keyed_send(lambda request: logging.getLogger("urllib3.connectionpool").debug("GET /data?key=%s HTTP/1.1", text))
    no_key_in(capture.lines)


def test_nothing_is_changed_while_no_key_is_held(capture):
    logger = logging.getLogger("urllib3.connectionpool")
    keyed_send(lambda request: None)  # the filter is on every logger now
    record = logger.makeRecord(logger.name, logging.DEBUG, __file__, 1, "%s %s", ("a", TEST_KEY), None)
    assert http_module._LOG_FILTER.filter(record) is True
    assert record.msg == "%s %s" and record.args == ("a", TEST_KEY)  # untouched: no key is held
    transport, _ = http_transport()
    try:
        transport.send(Request(endpoint="geography", product=ACS), SendContext(credential=KEY))  # not a keyed send
    finally:
        transport.close()


def test_a_record_that_cannot_be_formatted_is_dropped_while_a_key_is_held(capture):
    def write(request):
        logging.getLogger("urllib3.connectionpool").debug("%d items for %s", "not a number", URL)

    keyed_send(write)
    assert capture.lines == []


# --------------------------------------------------------------------------
# Several transports and sends
# --------------------------------------------------------------------------


def test_one_transport_closing_does_not_release_the_key_another_still_holds(capture):
    gate = threading.Event()
    slow_service = Held(gate=gate)
    slow, _ = http_transport(slow_service)
    fast, _ = http_transport()
    out = {}
    worker = threading.Thread(target=lambda: out.setdefault("reply", slow.send(data(), SendContext(credential=KEY))))
    worker.start()
    try:
        assert slow_service.inside.wait(WAIT)
        assert fast.send(data(), SendContext(credential=KEY)).outcome == "table"  # the same key, held and released
        fast.close()
        logging.getLogger("urllib3.connection").warning("Failed to parse headers (url=%s): %s", URL, "defects")
    finally:
        gate.set()
        worker.join(WAIT)
        slow.close()
    assert not worker.is_alive() and out["reply"].outcome == "table"
    no_key_in(capture.lines)


def test_two_credentials_with_the_same_key_do_not_release_each_other(capture):
    twin = Credential(TEST_KEY)
    gate = threading.Event()
    service = Held(gate=gate)
    first, _ = http_transport(service)
    worker = threading.Thread(target=first.send, args=(data(), SendContext(credential=KEY)))
    worker.start()
    try:
        assert service.inside.wait(WAIT)
        keyed_send(lambda request: None, credential=twin)
        logging.getLogger("urllib3.connectionpool").debug("still sending %s", URL)
    finally:
        gate.set()
        worker.join(WAIT)
        first.close()
    no_key_in(capture.lines)


def test_every_key_held_is_redacted(capture):
    gate = threading.Event()
    service = Held(gate=gate)
    first, _ = http_transport(service)
    worker = threading.Thread(target=first.send, args=(data(), SendContext(credential=OTHER)))
    worker.start()
    try:
        assert service.inside.wait(WAIT)
        keyed_send(lambda request: logging.getLogger("urllib3.connectionpool").debug("%s and %s", URL, OTHER_TEXT))
    finally:
        gate.set()
        worker.join(WAIT)
        first.close()
    no_key_in(capture.lines, KEY, OTHER)



# --------------------------------------------------------------------------
# Every field of a record, one snapshot of the keys per record
# --------------------------------------------------------------------------


@pytest.fixture
def fields():
    """A handler on ``urllib3`` that prints the fields a formatter may ask
    for: an ``extra=`` field and the thread's name, beside the message."""
    handler = Capture()
    handler.setFormatter(logging.Formatter("%(threadName)s %(message)s %(url)s"))
    top = logging.getLogger("urllib3")
    saved = top.level
    top.setLevel(logging.DEBUG)
    top.addHandler(handler)
    yield handler
    top.removeHandler(handler)
    top.setLevel(saved)


def test_a_key_in_an_extra_field_is_redacted(fields):
    keyed_send(lambda request: logging.getLogger("urllib3").debug("sending", extra={"url": URL}))
    no_key_in(fields.lines)
    assert "[redacted]" in fields.lines[0]


def test_a_key_in_the_threads_name_is_redacted(fields):
    def write(request):
        logger = logging.getLogger("urllib3")
        record = logger.makeRecord(logger.name, logging.DEBUG, __file__, 1, "sending", (), None, extra={"url": "-"})
        record.threadName = f"worker {URL}"
        logger.handle(record)

    keyed_send(write)
    no_key_in(fields.lines)


def test_a_key_in_a_nested_extra_field_or_in_bytes_is_redacted():
    handler = Capture()
    handler.setFormatter(logging.Formatter("%(message)s %(parts)s %(raw)s"))
    top = logging.getLogger("urllib3")
    saved = top.level
    top.setLevel(logging.DEBUG)
    top.addHandler(handler)
    try:
        keyed_send(lambda request: top.debug("x", extra={"parts": {"urls": [("a", URL)]}, "raw": URL.encode()}))
    finally:
        top.removeHandler(handler)
        top.setLevel(saved)
    no_key_in(handler.lines)


def test_a_key_split_between_two_fields_is_the_documented_exception(fields):
    """Each field alone holds no key, so neither is changed: a formatter
    that writes them side by side prints the key. The module's documentation
    names this case."""
    half = len(TEST_KEY) // 2
    keyed_send(lambda request: logging.getLogger("urllib3").debug("key=" + TEST_KEY[:half], extra={"url": TEST_KEY[half:]}))
    line = fields.lines[0].replace(" ", "")
    assert TEST_KEY in line
    assert "pieces in different fields" in " ".join(http_module.__doc__.split())


class Releasing:
    """An argument whose text, while it is being formatted, ends the last
    hold of the key."""

    def __init__(self, release):
        self.release = release

    def __str__(self):
        self.release()
        return URL


def test_a_hold_that_ends_while_a_record_is_formatted_changes_nothing(capture):
    release = http_module._LOG_GUARD.hold(KEY)
    logger = logging.getLogger("urllib3.connectionpool")
    logger.debug("request %s", Releasing(release))
    assert http_module._LOG_GUARD.redactor.count == 0
    no_key_in(capture.lines)


def test_a_message_that_is_not_text_is_redacted(capture):
    class Message:
        def __str__(self):
            return f"request {URL}"

    keyed_send(lambda request: logging.getLogger("urllib3.connectionpool").debug(Message()))
    no_key_in(capture.lines)
    assert "[redacted]" in capture.lines[0]


def test_a_logger_made_while_the_loggers_are_looked_through_is_covered_on_the_next_send(capture, monkeypatch):
    name = "urllib3.made.during.the.scan"
    logging.Logger.manager.loggerDict.pop(name, None)
    real = logging.getLogger
    made = []

    def making(*args):
        if not made:
            made.append(real(name))  # another thread makes a logger meanwhile
        return real(*args)

    monkeypatch.setattr(http_module._LOG_GUARD, "_looked", -1)
    monkeypatch.setattr(logging, "getLogger", making)
    keyed_send(lambda request: None)
    monkeypatch.setattr(logging, "getLogger", real)
    late = made[0]
    late.setLevel(logging.DEBUG)
    try:
        keyed_send(lambda request: late.debug("request %s", URL))
    finally:
        late.setLevel(logging.NOTSET)
    no_key_in(capture.lines)


def test_a_key_given_only_through_held_is_redacted_too(capture):
    held_text = "0123456789abcdef0123456789abcdef"
    held = Credential(held_text)
    transport, _ = http_transport(Held(lambda request: logging.getLogger("urllib3.connectionpool").debug("echo %s", held_text)))
    try:
        reply = transport.send(data(), SendContext(credential=KEY, held=(held,)))
        metadata = transport.send(Request(endpoint="geography", product=ACS), SendContext(held=lambda: (held,)))
    finally:
        transport.close()
    assert reply.outcome == "table" and metadata.outcome == "document"
    no_key_in(capture.lines, held)
    assert len(capture.lines) == 2
