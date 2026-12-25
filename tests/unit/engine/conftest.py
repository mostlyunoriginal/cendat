"""Fixtures for the engine tests.

Every test here is checked for threads it leaves running: a run thread, a
delivery thread, a send's thread or a cancel-callback thread still alive
shortly after the test is a failure. At the end of the session, no thread
the engine named (``cendat-...``, its timer included) may still be alive.
"""

import functools
import importlib
import os
import pkgutil
import sys
import threading
import time
import tracemalloc
import types

import pytest

import cendat.engine
from cendat.engine import Credential
from cendat.engine import permit as permit_module
from cendat.engine.clock import Timers
from cendat.engine.dispatch import EventDispatcher
from cendat.engine.supervisor import Supervisor, ThreadLife
from cendat.testing import TEST_KEY, ReferenceHarness, WorldHarness


#: Every crossing made while a permit was held, whoever swallowed the error.
CROSSED: list = []
#: How often each kind of crossing was looked at.
LOOKED: dict = {}
#: Every step taken while one of the engine's locks was held, whoever swallowed
#: the error: what, the locks by where they were made, and the thread.
STEPPED_UNDER: list = []
#: How often each lock of the engine was taken, by where it was made, and how
#: many steps, turns and turns aside were looked at.
TAKEN: dict = {}
STEPS = [0]

_holding = threading.local()


class NamedLock:
    """A lock of the engine's that knows who holds it."""

    def __init__(self, lock, name):
        self._lock, self._name = lock, name

    def acquire(self, blocking=True, timeout=-1):
        got = self._lock.acquire(blocking, timeout)
        if got:
            _holding.__dict__.setdefault("names", []).append(self._name)
            TAKEN[self._name] = TAKEN.get(self._name, 0) + 1
        return got

    def release(self):
        self._lock.release()
        _holding.names.remove(self._name)

    def locked(self):
        return self._lock.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


class NamingThreading(types.ModuleType):
    """``threading`` as a module of the engine sees it: the same, but for the
    locks it makes. What a test sets on it, it sets on the real one, and what
    a test takes off again, or sets back, is there as it was."""

    was: dict = {}

    def __getattr__(self, name):
        return getattr(threading, name)

    def __setattr__(self, name, value):
        self.was.setdefault(name, getattr(threading, name))
        setattr(threading, name, value)

    def __delattr__(self, name):
        setattr(threading, name, self.was[name])

    def Lock(self):
        return self._named(threading.Lock())

    def RLock(self):
        return self._named(threading.RLock())

    @staticmethod
    def _named(lock):
        made = sys._getframe(2)
        return NamedLock(lock, f"{os.path.basename(made.f_code.co_filename)}:{made.f_lineno}")


@pytest.fixture(scope="session", autouse=True)
def steps_are_checked():
    """No step of the permit is taken, no turn begun and none put aside while
    a lock the engine made is held, in any test. How often each lock was taken
    is written with the crossings."""
    patch = pytest.MonkeyPatch()
    modules = [importlib.import_module(f"cendat.engine.{m.name}") for m in pkgutil.iter_modules(cendat.engine.__path__)]
    naming = NamingThreading("threading")
    plain = type(threading.Lock())
    for module in modules:
        if getattr(module, "threading", None) is threading:
            patch.setattr(module, "threading", naming)
        for name, value in list(vars(module).items()):
            if isinstance(value, plain):
                patch.setattr(module, name, NamedLock(value, f"{module.__name__.rpartition('.')[2]}.{name}"))

    def held():
        STEPS[0] += 1
        names = tuple(getattr(_holding, "names", ()))
        if permit_module._current() is None:
            # Outside a turn a step hands nothing over. It is refused all the
            # same, for whoever calls that code next may be in one; but for a
            # run's own locks, under which its thread, in no turn, redacts the
            # event of a change of state.
            names = tuple(name for name in names if not name.startswith("run.py:"))
        if names:
            STEPPED_UNDER.append((sys._getframe(2).f_code.co_name, ", ".join(names), threading.current_thread().name))
        return names

    patch.setattr(permit_module, "LOCKS_HELD", held, raising=False)  # an older source has none: nothing is checked
    yield
    patch.undo()
    if os.environ.get("CENDAT_TEST_CROSSINGS"):
        with open(os.environ["CENDAT_TEST_CROSSINGS"], "a", encoding="utf-8") as f:
            f.write(f"steps looked at {STEPS[0]}; locks taken {sum(TAKEN.values())}: {dict(sorted(TAKEN.items()))}\n")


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
    marked(Supervisor, "wait_for_change", "a wait for the register")
    marked(Supervisor, "wait_changed", "a wait for the register")
    marked(ThreadLife, "start", "the start of a thread")
    marked(EventDispatcher, "join", "a wait for a delivery")
    yield
    patch.undo()
    if os.environ.get("CENDAT_TEST_CROSSINGS"):
        with open(os.environ["CENDAT_TEST_CROSSINGS"], "a", encoding="utf-8") as f:
            f.write(f"looked at {sum(LOOKED.values())}: {dict(sorted(LOOKED.items()))}\n")


def _nobody_else_is_at_work():
    """Whether the engine has no thread left, and no thread of the process is
    in the middle of its end (gone from Python's list, not yet from the
    system's, where the system can be asked)."""
    threads = threading.enumerate()
    try:
        native = len(os.listdir("/proc/self/task"))
    except OSError:
        native = 0
    return native <= len(threads) and not any(_engines(t) for t in threads)


@pytest.fixture(scope="session", autouse=True)
def tracing_is_switched_while_no_thread_ends():
    """Where the interpreter runs without its lock, a thread that ends while
    ``tracemalloc`` is switched off can bring the interpreter down, and every
    test after it (it needs no engine: a loop that starts and stops the tracing
    beside a few short threads does it in seconds). There, whoever measures
    memory waits first for the threads of the runs before to be gone."""
    if getattr(sys, "_is_gil_enabled", lambda: True)():
        yield
        return
    patch = pytest.MonkeyPatch()

    def alone(switch):
        @functools.wraps(switch)
        def switched(*args):
            deadline = time.monotonic() + 5.0  # a guard: an idle timer's thread ends in a fraction of a second
            while not _nobody_else_is_at_work() and time.monotonic() < deadline:
                time.sleep(0.005)
            return switch(*args)

        return switched

    patch.setattr(tracemalloc, "start", alone(tracemalloc.start))
    patch.setattr(tracemalloc, "stop", alone(tracemalloc.stop))
    yield
    patch.undo()


@pytest.fixture(autouse=True)
def no_permit_held_across_a_wait(permit_is_checked, steps_are_checked):
    CROSSED.clear()
    STEPPED_UNDER.clear()
    NamingThreading.was.clear()
    yield
    crossed, stepped = list(CROSSED), list(STEPPED_UNDER)
    CROSSED.clear()
    STEPPED_UNDER.clear()
    assert not crossed, f"a permit was held across: {crossed}"
    assert not stepped, f"a step was taken under a lock: {stepped}"


@pytest.fixture(autouse=True)
def forced_width(request):
    """``CENDAT_TEST_WIDTH=1`` runs the whole suite with one request a run out
    at a time (or as many as it says), but for the modules whose subject is the
    width (``OWN_WIDTH``)."""
    forced = os.environ.get("CENDAT_TEST_WIDTH")
    patch = pytest.MonkeyPatch()  # its own: a test may undo what it patched itself
    if forced and not getattr(request.module, "OWN_WIDTH", False):
        from cendat.engine.execute import _Execution

        patch.setattr(_Execution, "width", int(forced))
    yield
    patch.undo()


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
