"""A test-only switch that delays the engine's threads, to show that the
lifecycle tests do not depend on how soon a thread runs.

With ``CENDAT_TEST_DELAY_THREADS`` set to a number of milliseconds, every
thread whose name begins ``cendat-`` waits that long before its target
runs (a late worker entry), and every activity its own thread ends waits
that long before it leaves the register (a late cleanup). Both are orders
the engine must accept; a test that fails with the switch on depends on
scheduling it does not control. Off (the default), nothing changes.

A test module turns it on for itself with ``delayed_threads`` imported
into its namespace and ``pytestmark = pytest.mark.usefixtures("delayed_threads")``.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from cendat.engine import supervisor as supervisor_module


def _delay() -> float:
    try:
        return max(0.0, float(os.environ.get("CENDAT_TEST_DELAY_THREADS", "0") or 0)) / 1000.0
    except ValueError:
        return 0.0


@pytest.fixture
def delayed_threads(monkeypatch):
    delay = _delay()
    if not delay:
        yield
        return
    real_run = threading.Thread.run
    real_end = supervisor_module.Activity.end

    def run(self):
        if self.name.startswith("cendat-"):
            time.sleep(delay)  # a late entry: the thread is scheduled after its starter goes on
        return real_run(self)

    def end(self):
        if self.thread is threading.current_thread() and self.thread.name.startswith("cendat-"):
            time.sleep(delay)  # a late cleanup: the activity leaves the register after what it did is seen
        return real_end(self)

    monkeypatch.setattr(threading.Thread, "run", run)
    monkeypatch.setattr(supervisor_module.Activity, "end", end)
    yield
