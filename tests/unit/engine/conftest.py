"""Fixtures for the engine tests.

Every test here is checked for threads it leaves running: a run thread, a
delivery thread or a cancel-callback thread still alive shortly after the
test is a failure.
"""

import threading
import time

import pytest

from cendat.engine import Credential
from cendat.testing import TEST_KEY, ReferenceHarness


@pytest.fixture
def key():
    return Credential(TEST_KEY)


@pytest.fixture
def harness():
    """The engine under test for the acceptance exercise. To run the
    exercise against another engine, override this fixture with that
    engine's harness."""
    h = ReferenceHarness()
    yield h
    h.close()


def _ours(thread):
    return thread.name.startswith(("cendat-run-", "cendat-events-", "cendat-cancel-"))


@pytest.fixture(autouse=True)
def no_threads_left():
    before = {t.ident for t in threading.enumerate()}
    yield
    deadline = time.monotonic() + 30.0  # a guard: threads end in milliseconds
    while True:
        left = [t for t in threading.enumerate() if t.ident not in before and t.is_alive() and _ours(t)]
        if not left or time.monotonic() > deadline:
            break
        time.sleep(0.01)
    assert not left, f"threads left running: {[t.name for t in left]}"
