"""Three questions every engine answers: whether a text holds a key it
holds (``Engine.holds_key``), whether it holds a key of its own now
(``Engine.has_credential``), and whether a thread is one it started and
that has not ended (``Engine.owns_thread``).

A front end asks the first before it shows or sends a value a person typed,
the second to tell a refused key from a missing one, and the third before
it closes the engine from a callback. All are part of the interface: an
engine that cannot answer them cannot be made."""

from __future__ import annotations

import inspect
import logging
import threading

import pytest

import cendat.testing  # noqa: F401 - imports every engine the test kit defines
from cendat.contracts import NATION, LevelRef, ProductRef, Query, RunFinished, Target, Variables
from cendat.engine import Credential, Engine, create_engine
from cendat.engine.clock import VirtualClock
from cendat.engine.core import CoreEngine
from cendat.testing import TEST_KEY, ReferenceEngine
from cendat.testing.catalog_kit import MetadataService
from cendat.testing.transport import FakeTransport
from cendat.testing.world import World

WAIT = 30.0
OTHER_KEY = "fedcba9876543210fedcba9876543210"
ACS = ProductRef(dataset="acs/acs5", vintage=2023)
STATE = LevelRef(name="state", sumlev="040")
QUERY = Query(targets=(Target(product=ACS, level=STATE, measures=Variables(names=("B01001_001E",))),), scope=NATION)


class HeldTransport(FakeTransport):
    """The fake services' transport, holding every data request until
    ``go`` is set, and recording the thread that sends it."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entered = threading.Event()
        self.go = threading.Event()
        self.senders: list = []

    def send(self, request, context):
        if request.endpoint == "data":
            self.senders.append(threading.current_thread())
            self.entered.set()
            if not self.go.wait(WAIT):
                raise AssertionError("the test never let the held request go")
        return super().send(request, context)


def make_engine(credential=None, transport_type=FakeTransport):
    clock = VirtualClock()
    transport = transport_type(MetadataService(World()), clock=clock)
    return create_engine(credential, transport=transport, clock=clock), transport


@pytest.fixture
def engines():
    made = []

    def make(credential=None, transport_type=FakeTransport):
        engine, transport = make_engine(credential, transport_type)
        made.append((engine, transport))
        return engine, transport

    yield make
    for engine, transport in made:
        go = getattr(transport, "go", None)
        if go is not None:
            go.set()
        engine.close(5)


def all_subclasses(cls):
    out, stack = [], list(cls.__subclasses__())
    while stack:
        sub = stack.pop()
        out.append(sub)
        stack.extend(sub.__subclasses__())
    return out


# --------------------------------------------------------------------------
# The interface
# --------------------------------------------------------------------------


def test_the_questions_are_abstract_members_of_the_interface():
    assert {"holds_key", "owns_thread", "has_credential"} <= set(Engine.__abstractmethods__)
    assert isinstance(inspect.getattr_static(Engine, "has_credential"), property)
    assert list(inspect.signature(Engine.holds_key).parameters) == ["self", "text"]
    owns = inspect.signature(Engine.owns_thread).parameters
    assert list(owns) == ["self", "thread"] and owns["thread"].default is None


def test_an_engine_without_them_cannot_be_made():
    asked = {"holds_key", "owns_thread", "has_credential"}
    others = set(Engine.__abstractmethods__) - asked
    body = {name: (lambda self, *args, **kwargs: None) for name in others}
    Partial = type("Partial", (Engine,), body)
    with pytest.raises(TypeError) as caught:
        Partial()
    assert all(name in str(caught.value) for name in asked)
    Whole = type("Whole", (Partial,), {"holds_key": lambda self, text: False,
                                       "owns_thread": lambda self, thread=None: False,
                                       "has_credential": property(lambda self: False)})
    assert isinstance(Whole(), Engine)


def test_every_engine_of_the_package_answers_both():
    found = [c for c in all_subclasses(Engine) if c.__module__.startswith("cendat.")]
    assert CoreEngine in found and ReferenceEngine in found
    for cls in found:
        assert not inspect.isabstract(cls), cls.__name__
        for name in ("holds_key", "owns_thread", "has_credential"):
            assert inspect.getattr_static(cls, name) is not inspect.getattr_static(Engine, name), (cls.__name__, name)


# --------------------------------------------------------------------------
# holds_key
# --------------------------------------------------------------------------


def test_the_engines_own_key_is_found_in_any_form_the_redactor_removes(engines):
    engine, _ = engines(Credential(TEST_KEY))
    for text in (TEST_KEY, f"get=NAME&key={TEST_KEY}", TEST_KEY.upper(),
                 "".join(f"%{ord(c):02x}" for c in TEST_KEY), TEST_KEY.encode("ascii")):
        assert engine.holds_key(text) is True
        assert engine.redactor.redact(text) != text or isinstance(text, bytes)
    for text in ("", "B01001_001E", TEST_KEY[:-1], OTHER_KEY, b"bytes without it"):
        assert engine.holds_key(text) is False


def test_holds_key_answers_false_for_anything_that_is_not_text_and_never_raises(engines):
    engine, _ = engines(Credential(TEST_KEY))
    for value in (None, 42, 4.5, [TEST_KEY], {TEST_KEY: 1}, object()):
        assert engine.holds_key(value) is False


def test_an_engine_without_a_key_holds_none(engines):
    engine, _ = engines()
    assert engine.holds_key(TEST_KEY) is False


def test_a_key_set_later_is_held_and_a_key_replaced_is_no_longer(engines):
    engine, _ = engines()
    engine.set_credential(Credential(TEST_KEY))
    assert engine.holds_key(TEST_KEY) is True
    engine.set_credential(Credential(OTHER_KEY))
    assert engine.holds_key(OTHER_KEY) is True and engine.holds_key(TEST_KEY) is False
    engine.set_credential(None)
    assert engine.holds_key(OTHER_KEY) is False


def test_a_replaced_key_a_run_still_uses_is_held_until_the_run_ends(engines):
    engine, transport = engines(Credential(TEST_KEY), HeldTransport)
    run = engine.start(QUERY)
    assert transport.entered.wait(WAIT)
    engine.set_credential(Credential(OTHER_KEY))
    assert engine.holds_key(TEST_KEY) is True  # the run in progress still sends it
    transport.go.set()
    run.result(timeout=WAIT).close()
    run.wait(WAIT)
    # The run released its key when it ended; nothing else holds it.
    assert engine.holds_key(TEST_KEY) is False and engine.holds_key(OTHER_KEY) is True


def test_holds_key_answers_after_close(engines):
    engine, _ = engines(Credential(TEST_KEY))
    assert engine.holds_key(TEST_KEY) is True
    assert engine.close(5) == ()
    assert engine.holds_key(TEST_KEY) is False  # close() released the key
    assert engine.holds_key("anything") is False


def test_a_text_that_cannot_be_searched_counts_as_holding_a_key(engines, monkeypatch, caplog):
    engine, _ = engines(Credential(TEST_KEY))

    def broken(data):
        raise MemoryError("too large to search")

    monkeypatch.setattr(engine.redactor, "occurs_in", broken)
    with caplog.at_level(logging.DEBUG, logger="cendat"):
        assert engine.holds_key("a text") is True
    assert TEST_KEY not in caplog.text


def test_holds_key_logs_nothing_and_never_returns_the_key(engines, caplog):
    engine, _ = engines(Credential(TEST_KEY))
    with caplog.at_level(logging.DEBUG, logger="cendat"):
        answers = [engine.holds_key(t) for t in (TEST_KEY, f"x{TEST_KEY}x", "nothing")]
    assert answers == [True, True, False]
    assert caplog.records == []


# --------------------------------------------------------------------------
# has_credential
# --------------------------------------------------------------------------


def test_has_credential_follows_the_engines_own_key(engines):
    engine, _ = engines()
    assert engine.has_credential is False
    engine.set_credential(Credential(TEST_KEY))
    assert engine.has_credential is True
    engine.set_credential(None)
    assert engine.has_credential is False
    made, _ = engines(Credential(TEST_KEY))
    assert made.has_credential is True
    assert made.close(5) == ()
    assert made.has_credential is False  # close() released it


def test_has_credential_is_the_engines_key_not_a_runs(engines):
    engine, transport = engines(Credential(TEST_KEY), HeldTransport)
    run = engine.start(QUERY)
    assert transport.entered.wait(WAIT)
    engine.set_credential(None)
    # The run still sends its key, but a run started now would send none.
    assert engine.has_credential is False and engine.holds_key(TEST_KEY) is True
    transport.go.set()
    run.result(timeout=WAIT).close()


# --------------------------------------------------------------------------
# owns_thread
# --------------------------------------------------------------------------


def test_the_calling_thread_and_a_users_thread_are_not_the_engines(engines):
    engine, _ = engines(Credential(TEST_KEY))
    assert engine.owns_thread() is False
    assert engine.owns_thread(threading.current_thread()) is False
    answers = []
    mine = threading.Thread(target=lambda: answers.append(engine.owns_thread()), name="cendat-mine")
    mine.start()
    mine.join(WAIT)
    assert not mine.is_alive() and answers == [False]
    assert engine.owns_thread(mine) is False


def test_a_run_its_delivery_and_its_send_are_the_engines_and_not_another_engines(engines):
    engine, transport = engines(Credential(TEST_KEY), HeldTransport)
    other, _ = engines(Credential(TEST_KEY))
    seen = {}
    delivered = threading.Event()

    def on_event(event):
        if isinstance(event, RunFinished):
            seen["delivery"] = threading.current_thread()
            seen["own"] = engine.owns_thread()
            seen["other"] = other.owns_thread()
            delivered.set()

    run = engine.start(QUERY, on_event=on_event)
    assert transport.entered.wait(WAIT)
    (sender,) = transport.senders
    (runner,) = [t for t in threading.enumerate() if t.name == f"cendat-run-{run.id}"]
    assert engine.owns_thread(sender) is True and engine.owns_thread(runner) is True
    assert other.owns_thread(sender) is False and other.owns_thread(runner) is False
    transport.go.set()
    run.result(timeout=WAIT).close()
    assert delivered.wait(WAIT)
    assert seen["own"] is True and seen["other"] is False
    # Once the engine's threads have ended, they are not its own any more.
    assert engine.close(5) == ()
    for thread in (sender, runner, seen["delivery"]):
        assert not thread.is_alive()
        assert engine.owns_thread(thread) is False


def test_owns_thread_takes_a_thread_or_none(engines):
    engine, _ = engines()
    for value in ("cendat-run-1", 1, object()):
        with pytest.raises(TypeError):
            engine.owns_thread(value)


def test_owns_thread_answers_after_close(engines):
    engine, _ = engines()
    engine.close(5)
    assert engine.owns_thread() is False
