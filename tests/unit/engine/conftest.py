"""Fixtures for the engine tests, which need Python 3.11 or later.

On older Pythons nothing in this directory is collected: the packages under
test parse there but use dataclass options that only 3.10 and 3.11 added.

Every test here is checked for threads it leaves running: a run thread or a
delivery thread still alive shortly after the test is a failure.
"""

import sys
import threading
import time

import pytest

if sys.version_info < (3, 11):
    collect_ignore_glob = ["*.py"]
else:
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
    return thread.name.startswith(("cendat-run-", "cendat-events-"))


@pytest.fixture(autouse=True)
def no_threads_left():
    before = {t.ident for t in threading.enumerate()}
    yield
    deadline = time.monotonic() + 5.0
    while True:
        left = [t for t in threading.enumerate() if t.ident not in before and t.is_alive() and _ours(t)]
        if not left or time.monotonic() > deadline:
            break
        time.sleep(0.01)
    assert not left, f"threads left running: {[t.name for t in left]}"
