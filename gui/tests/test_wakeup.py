"""The queued wake-up: requests from any thread, drains on the window's."""

import threading
import time

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication  # noqa: E402

from cendat.contracts import RunState  # noqa: E402
from cendat.engine import Credential  # noqa: E402
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario, county_case  # noqa: E402

from cendat_gui.controller import TabController  # noqa: E402
from cendat_gui.wakeup import Wakeup  # noqa: E402

BOUND = 10.0


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(["cendat-test"])


def pump(app, predicate, timeout=BOUND):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.002)
    app.processEvents()
    return predicate()


def test_many_requests_from_many_threads_make_one_drain_on_the_window_thread(app):
    calls = []
    wake = Wakeup(lambda: calls.append(threading.get_ident()))
    threads = [threading.Thread(target=lambda: [wake.request() for _ in range(50)]) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(BOUND)
    assert wake.requests == 400
    assert calls == []  # nothing runs until the window's thread turns its loop
    assert pump(app, lambda: len(calls) >= 1)
    app.processEvents()
    assert calls == [threading.get_ident()]


def test_a_request_during_a_drain_makes_exactly_one_more(app):
    calls = []
    wake = Wakeup()

    def drain():
        calls.append(1)
        if len(calls) == 1:
            wake.request()
            wake.request()

    wake.set_drain(drain)
    wake.request()
    assert pump(app, lambda: len(calls) == 2)
    for _ in range(5):
        app.processEvents()
    assert len(calls) == 2


def test_after_close_requests_are_ignored(app):
    calls = []
    wake = Wakeup(lambda: calls.append(1))
    wake.request()
    wake.close()
    for _ in range(5):
        app.processEvents()
    wake.request()
    for _ in range(5):
        app.processEvents()
    assert calls == []


def test_a_request_after_the_qt_object_is_deleted_does_not_raise(app):
    wake = Wakeup(lambda: None)
    from shiboken6 import Shiboken

    Shiboken.delete(wake)
    wake.request()  # a late event from the engine's thread after the tab is gone


def test_a_run_reaches_its_end_through_wake_ups_alone(app):
    case = county_case()
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    wake = Wakeup()
    ctl = TabController(engine, wake.request)
    updates = []
    wake.set_drain(lambda: updates.append(ctl.drain()))
    try:
        ctl.start(case.query)
        assert pump(app, lambda: ctl.last_state is not None)
        assert ctl.last_state == RunState.COMPLETED and ctl.result is not None
        assert sum(u.published for u in updates) == 1
        assert wake.drains <= wake.requests
    finally:
        ctl.close()
        wake.close()
        engine.close(timeout=5)
