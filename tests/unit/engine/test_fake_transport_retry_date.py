"""A ``Retry-After`` written as a date, through the fake transport: read
against the transport's clock, never against today's date."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

import cendat.engine.replies as replies_module
from cendat.contracts import ProductRef, Request
from cendat.contracts.transport import SendContext
from cendat.engine import Credential
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY, FakeCensusAPI, FakeTransport, HttpResponse, World

ACS = ProductRef(dataset="acs/acs5", vintage=2023)
BASE = datetime(2031, 3, 4, 5, 6, 7, tzinfo=timezone.utc)


class Busy(FakeCensusAPI):
    """The fake services, answering every request 503 with a dated wait and no ``Date``."""

    def __init__(self, when):
        super().__init__(World())
        self.when = when

    def __call__(self, request):
        return HttpResponse(503, (("Retry-After", format_datetime(self.when, usegmt=True)),), b"")


@pytest.mark.parametrize("epoch, wait", [(BASE, 60.0), (BASE.replace(tzinfo=None), 60.0), (BASE + timedelta(seconds=90), 0.0)],
                         ids=["aware", "no-time-zone", "already-passed"])
def test_a_dated_wait_without_a_date_header_is_read_against_the_virtual_clock(epoch, wait, monkeypatch):
    # The system's time is far from the clock's: a reading against it would give 0 or the cap.
    monkeypatch.setattr(replies_module, "_system_now", lambda: BASE - timedelta(days=400))
    transport = FakeTransport(Busy(BASE + timedelta(seconds=60)), clock=VirtualClock(epoch=epoch))
    request = Request(endpoint="data", product=ACS, get=("NAME",), for_=("state", ("44",)))
    reply = transport.send(request, SendContext(credential=Credential(TEST_KEY)))
    assert reply.status == 503 and reply.outcome == "retryable"
    assert reply.retry_after == wait
