"""Fixtures for the engine tests.

Every test here is checked for threads it leaves running: a run thread, a
delivery thread, a send's thread or a cancel-callback thread still alive
shortly after the test is a failure. At the end of the session, no thread
the engine named (``cendat-...``, its timer included) may still be alive.
"""

import functools
import os
import sys
import threading
import time

import pytest

from cendat.engine import Credential
from cendat.engine import permit as permit_module
from cendat.engine.catalog import MetadataCatalog
from cendat.engine.clock import Timers
from cendat.engine.dispatch import EventDispatcher
from cendat.engine.supervisor import Supervisor, ThreadLife
from cendat.testing import TEST_KEY, ReferenceHarness, WorldHarness


#: Every crossing made while a permit was held, whoever swallowed the error.
CROSSED: list = []
#: How often each kind of crossing was looked at.
LOOKED: dict = {}


@pytest.fixture(scope="session", autouse=True)
def permit_is_checked():
    """No permit is held across a wait, a file, a post or a thread's start,
    in any test: the engine's own marks are checked, and so are the crossings
    in modules that have none. How many were looked at is written to the file
    the environment names (``CENDAT_TEST_CROSSINGS``), if it names one."""
    patch = pytest.MonkeyPatch()
    real = permit_module.crossing

    @functools.wraps(real)
    def crossing(what):
        LOOKED[what] = LOOKED.get(what, 0) + 1
        try:
            real(what)
        except AssertionError:
            CROSSED.append((what, threading.current_thread().name))
            raise

    for module in list(sys.modules.values()):
        if getattr(module, "crossing", None) is real:
            patch.setattr(module, "crossing", crossing)
    patch.setattr(permit_module, "CHECKED", True)

    def marked(cls, name, what):
        call = getattr(cls, name)

        @functools.wraps(call)
        def checked(*args, **kwargs):
            crossing(what)
            return call(*args, **kwargs)

        patch.setattr(cls, name, checked)

    marked(Timers, "wait", "a wait for a time")
    marked(Timers, "parked", "a parked owner")
    marked(Supervisor, "wait_for_change", "a wait for a place")
    marked(Supervisor, "wait_changed", "a wait for a place")
    marked(ThreadLife, "start", "the start of a thread")
    marked(EventDispatcher, "join", "a wait for a delivery")
    marked(MetadataCatalog, "_until_settled", "a wait for a fetch")
    yield
    patch.undo()
    if os.environ.get("CENDAT_TEST_CROSSINGS"):
        with open(os.environ["CENDAT_TEST_CROSSINGS"], "a", encoding="utf-8") as f:
            f.write(f"looked at {sum(LOOKED.values())}: {dict(sorted(LOOKED.items()))}\n")


@pytest.fixture(autouse=True)
def no_permit_held_across_a_wait(permit_is_checked):
    CROSSED.clear()
    yield
    crossed = list(CROSSED)
    CROSSED.clear()
    assert not crossed, f"a permit was held across: {crossed}"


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


@pytest.fixture
def production_harness():
    """The production assembly under test (``create_engine`` over the fake
    services) for the acceptance exercise: every scenario but those that
    need what no metadata document states
    (:data:`cendat.testing.world_harness.SCRIPTED`), which run on
    ``harness``."""
    h = WorldHarness()
    yield h
    h.close()


@pytest.fixture
def scenario_harness(request):
    """The harness one scenario of the acceptance exercise runs on, by its
    name (without ``exercise_``): ``harness`` (the scripted reference
    engine) for those :data:`cendat.testing.world_harness.SCRIPTED` names,
    and why; ``production_harness`` for every other."""
    from cendat.testing.world_harness import SCRIPTED

    def pick(name):
        return request.getfixturevalue("harness" if name in SCRIPTED else "production_harness")

    return pick


def _ours(thread):
    return thread.name.startswith(("cendat-run-", "cendat-events-", "cendat-cancel-", "cendat-send-"))


def _engines(thread):
    """A thread the engine named: a run, a delivery, a send, a helper, its
    timer (which ends shortly after its last send)."""
    return thread.name.startswith("cendat-")


@pytest.fixture(scope="session", autouse=True)
def no_engine_thread_at_the_end():
    yield
    deadline = time.monotonic() + 30.0  # a guard: threads end in milliseconds
    while True:
        left = [t for t in threading.enumerate() if t.is_alive() and _engines(t)]
        if not left or time.monotonic() > deadline:
            break
        time.sleep(0.01)
    assert not left, f"engine threads alive at the end of the session: {[t.name for t in left]}"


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
