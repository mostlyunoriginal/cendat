"""``Engine.check``: every problem the engine can find in a query without the
key, all at once.

What the metadata's facts report (an unknown product, level, group or
variable; an option the product cannot meet) and the scope's misfits,
returned as issues. Run on the production assembly over the test kit's fake
services at the transport: it reads metadata only (nothing keyed is sent,
with a key set or without one), is cancellable, raises what a failed
metadata read raises, and is refused once the engine is closing. It is
pinned against ``plan``: for each wrong query below, the codes ``plan``
raises before its first keyed send are among those ``check`` reports."""

import threading

import pytest

from cendat.contracts import (
    Clause,
    CendatError,
    Group,
    LevelRef,
    MetadataUnavailableError,
    OperationCancelled,
    Options,
    ProductRef,
    Query,
    RunStateError,
    Target,
    Variables,
)
from cendat.engine import CancelToken, Credential, create_engine
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY
from cendat.testing.fake_api import FakeCensusAPI
from cendat.testing.harness import Fault
from cendat.testing.transport import FakeTransport
from cendat.testing.world import ACS5_2022, ACS5_2023, COUNTY, STATE, TRACT, UNNAMED, World

WAIT = 30.0
POP = Variables(names=("B01001_001E",))


def _query(*targets, scope=(Clause(where={"state": "10"}),), options=Options()):
    return Query(targets=tuple(targets), scope=scope, options=options)


def _target(product=ACS5_2023, level=COUNTY, measures=POP):
    return Target(product=product, level=level, measures=measures)


@pytest.fixture
def fake():
    transport = FakeTransport(FakeCensusAPI(World()), clock=VirtualClock())
    made = []

    def make(credential=Credential(TEST_KEY)):
        engine = create_engine(credential, transport=transport)
        made.append(engine)
        return engine

    yield transport, make
    transport.lift_all()
    for engine in made:
        engine.close(5)


def _codes(issues):
    return sorted({i.code for i in issues})


#: Wrong queries, each with the codes ``check`` reports.
WRONG = {
    "unknown product": (
        _query(_target(product=ProductRef(dataset="acs/acs9", vintage=2023))),
        ["selection.unknown_product"],
    ),
    "unknown level": (
        _query(_target(level=LevelRef(name="place", sumlev="160", requires=("state",)))),
        ["selection.unknown_level"],
    ),
    "unknown variable": (
        _query(_target(measures=Variables(names=("B01001_001E", "B99999_001E")))),
        ["selection.unknown_variable"],
    ),
    "a variable one vintage lacks": (
        _query(_target(product=ACS5_2022, measures=Variables(names=("B01001_003E",))),
               _target(product=ACS5_2023, measures=Variables(names=("B01001_003E",)))),
        ["selection.unknown_variable"],
    ),
    "unknown group": (
        _query(_target(measures=Group(name="B99999"))),
        ["selection.unknown_group"],
    ),
    "an option the product cannot meet": (
        _query(_target(product=UNNAMED), options=Options(names=True)),
        ["options.unsupported"],
    ),
    "a clause that fits no level": (
        _query(_target(level=STATE), scope=(Clause(where={"state": "10", "county": "001"}),)),
        ["scope.clause_applies_to_nothing", "scope.level_unrestricted"],
    ),
    "a clause limited to a level that lacks its key": (
        _query(_target(level=STATE), scope=(Clause(where={"county": "001"}, levels=(STATE,)),)),
        ["scope.key_not_in_hierarchy", "scope.level_unrestricted"],
    ),
    "a level no clause applies to": (
        _query(_target(level=STATE), _target(level=TRACT),
               scope=(Clause(where={"state": "10", "county": "001"}),)),
        ["scope.level_unrestricted"],
    ),
    "a name and a scope, both wrong": (
        _query(_target(level=STATE, measures=Variables(names=("B99999_001E",))),
               scope=(Clause(where={"state": "10", "county": "001"}),)),
        ["scope.clause_applies_to_nothing", "scope.level_unrestricted", "selection.unknown_variable"],
    ),
}


@pytest.mark.parametrize("name", sorted(WRONG))
def test_check_reports_every_problem_and_plan_raises_some_of_them_before_any_keyed_send(fake, name):
    transport, make = fake
    query, expected = WRONG[name]
    engine = make()
    issues = engine.check(query)
    assert isinstance(issues, tuple) and _codes(issues) == expected
    assert not any(s.keyed for s in transport.sends())
    with pytest.raises(CendatError) as caught:
        engine.plan(query)
    planned = {i.code for i in caught.value.issues}
    assert planned and planned <= set(expected)
    assert not any(s.keyed for s in transport.sends())  # plan refused it before its first keyed send


def test_each_issue_carries_its_field_and_path(fake):
    _transport, make = fake
    query, _ = WRONG["unknown variable"]
    (issue,) = make().check(query)
    assert issue.field == "variables" and issue.path == ("targets", 0, "measures", "names", 1)
    assert issue.value == "B99999_001E" and issue.product == ACS5_2023
    query, _ = WRONG["a variable one vintage lacks"]
    (issue,) = make().check(query)
    assert issue.product == ACS5_2022 and issue.path[:2] == ("targets", 0)


def test_a_query_with_no_problem_gives_nothing_and_plans(fake):
    transport, make = fake
    engine = make()
    query = _query(_target(level=STATE), _target(level=COUNTY), _target(level=TRACT, measures=Group(name="B01001")),
                   scope=(Clause(where={"state": "10"}, levels=(STATE,)),
                          Clause(where={"state": "10", "county": ("001", "003")}, levels=(COUNTY, TRACT))),
                   options=Options(names=True, geoids=True))
    assert engine.check(query) == ()
    assert not any(s.keyed for s in transport.sends())
    assert engine.plan(query).work


@pytest.mark.parametrize("keyed", [True, False])
def test_nothing_keyed_is_sent_with_a_key_or_without(fake, keyed):
    transport, make = fake
    engine = make(Credential(TEST_KEY) if keyed else None)
    for query, _expected in WRONG.values():
        engine.check(query)
    assert engine.check(_query(_target())) == ()
    sends = transport.sends()
    assert sends and all(s.kind == "metadata" and not s.keyed for s in sends)


def test_a_cancelled_check_raises_operation_cancelled(fake):
    _transport, make = fake
    token = CancelToken()
    token.cancel()
    with pytest.raises(OperationCancelled):
        make().check(_query(_target()), cancel=token)


def test_a_check_cancelled_while_metadata_is_read_ends_at_once(fake):
    transport, make = fake
    engine = make()
    held = transport.inject(Fault("metadata", "stall", times=1))
    token = CancelToken()
    outcome = {}

    def body():
        try:
            outcome["value"] = engine.check(_query(_target()), cancel=token)
        except BaseException as exc:  # noqa: BLE001 - looked at below
            outcome["error"] = exc

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    assert held.wait_entered(WAIT)
    token.cancel()
    thread.join(WAIT)
    assert not thread.is_alive()
    assert isinstance(outcome.get("error"), OperationCancelled)


def test_a_failed_metadata_read_raises_as_the_catalog_raised_it(fake):
    transport, make = fake
    transport.inject(Fault("metadata", "fail_final"))
    with pytest.raises(MetadataUnavailableError):
        make().check(_query(_target()))


def test_check_is_refused_once_the_engine_is_closing(fake):
    _transport, make = fake
    engine = make()
    assert engine.close(5) == ()
    with pytest.raises(RunStateError) as caught:
        engine.check(_query(_target()))
    assert caught.value.issues[0].code == "run.bad_state"


def test_check_takes_a_query(fake):
    _transport, make = fake
    with pytest.raises(CendatError) as caught:
        make().check("acs/acs5")
    assert caught.value.issues[0].code == "query.bad_value"


def test_a_query_holding_the_key_is_reported_without_the_key(fake):
    transport, make = fake
    engine = make()
    query = _query(_target(measures=Variables(names=("B01001_001E", TEST_KEY))))
    issues = engine.check(query)
    assert _codes(issues) == ["query.contains_key"]
    assert all(TEST_KEY not in (i.message + str(i.value)) for i in issues)
    assert not transport.sends()  # refused before anything is read


def test_check_is_on_the_engine_interface_after_plan():
    from cendat.engine.base import Engine

    names = [n for n in vars(Engine) if not n.startswith("_")]
    assert names.index("check") == names.index("plan") + 1
    assert "check" in Engine.__abstractmethods__


class _Gated:
    """The engine's metadata source, held at a gate once it has read the
    facts; ``raises``: it then reports a cancel it was given (as a source
    that looks at its token does), else it returns the facts regardless."""

    def __init__(self, inner, raises):
        self.inner = inner
        self.raises = raises
        self.entered = threading.Event()
        self.gate = threading.Event()

    def facts(self, query, *, cancel=None):
        facts = self.inner.facts(query)
        self.entered.set()
        assert self.gate.wait(WAIT)
        if self.raises and cancel is not None and cancel.cancelled:
            from cendat.contracts.catalog import cancelled_error

            raise cancelled_error()
        return facts

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _held_check(engine, query, cancel=None):
    outcome = {}

    def body():
        try:
            outcome["value"] = engine.check(query, cancel=cancel)
        except BaseException as exc:  # noqa: BLE001 - looked at by the test
            outcome["error"] = exc

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    return thread, outcome


@pytest.mark.parametrize("raises", [False, True])
def test_a_cancel_that_arrives_while_the_facts_are_read_ends_the_check(fake, raises):
    _transport, make = fake
    engine = make()
    gated = engine._metadata = _Gated(engine._metadata, raises)
    token = CancelToken()
    thread, outcome = _held_check(engine, _query(_target()), token)
    assert gated.entered.wait(WAIT)
    token.cancel()
    gated.gate.set()
    thread.join(WAIT)
    assert not thread.is_alive() and isinstance(outcome.get("error"), OperationCancelled)


@pytest.mark.parametrize("raises", [False, True])
def test_a_close_that_begins_while_the_facts_are_read_refuses_the_check(fake, raises, monkeypatch):
    # close() stops being open first and sets the tokens of what it found
    # afterwards. Here the setting of every token is held until the check
    # has ended, so the check is released while the engine is closing and
    # its own token is not yet cancelled: the closing engine is what
    # decides, not the token.
    _transport, make = fake
    engine = make()
    gated = engine._metadata = _Gated(engine._metadata, raises)
    closing = threading.Event()  # set by the closing thread before it calls close()
    held = threading.Event()  # set when the close is about to set a token
    checked = threading.Event()  # set when the check has ended
    for name in ("cancel", "cancel_deferred", "cancel_and_wake"):
        real = getattr(CancelToken, name)

        def method(self, *args, _real=real, **kwargs):
            if closing.is_set() and not checked.is_set():
                held.set()
                assert checked.wait(WAIT), "the check did not end while the close held its tokens"
            return _real(self, *args, **kwargs)

        monkeypatch.setattr(CancelToken, name, method)
    thread, outcome = _held_check(engine, _query(_target()))
    assert gated.entered.wait(WAIT), "the check never read its facts"

    def close():
        closing.set()
        engine.close(WAIT)

    closer = threading.Thread(target=close, daemon=True)
    closer.start()
    try:
        assert held.wait(WAIT), "the close never came to setting a token"
        assert not engine.supervisor.is_open
        gated.gate.set()
        thread.join(WAIT)
        assert not thread.is_alive(), "the check did not end"
    finally:
        checked.set()
        gated.gate.set()
        closer.join(WAIT)
    assert not closer.is_alive(), "the close did not end"
    assert isinstance(outcome.get("error"), RunStateError), outcome
    assert outcome["error"].issues[0].code == "run.bad_state"


@pytest.mark.parametrize("raises", [False, True])
def test_a_close_that_begins_after_the_check_returned_changes_nothing(fake, raises):
    _transport, make = fake
    engine = make()
    gated = engine._metadata = _Gated(engine._metadata, raises)
    gated.gate.set()
    assert engine.check(_query(_target())) == ()
    engine.close(WAIT)
