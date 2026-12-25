"""A limit the caller gave can be told from a default (``Budgets.given``,
``RunSettings.given``), whatever is done with the settings in between, and a
default is an ordinary number to everyone else."""

import copy
import dataclasses
import json
import pickle

import pytest

from cendat.contracts import Budgets, QueryError, RunSettings

LIMITS = tuple(f.name for f in dataclasses.fields(Budgets))


@pytest.mark.parametrize("name", LIMITS)
def test_a_number_equal_to_the_default_is_given_when_it_is_passed(name):
    default = getattr(Budgets(), name)
    assert not Budgets().given(name)
    plain = Budgets(**{name: int(default)})
    assert plain.given(name) and getattr(plain, name) == default
    assert not Budgets(**{name: default}).given(name), "a default taken from settings stays one"
    assert [n for n in LIMITS if plain.given(n)] == [name]


def test_a_default_stays_one_through_every_copy():
    b, s = Budgets(rows=5), RunSettings(retries=1, budgets=Budgets(rows=5))
    for made in (dataclasses.replace(b, work=7), copy.copy(b), copy.deepcopy(b), pickle.loads(pickle.dumps(b))):
        assert made.given("rows") and not made.given("reply_bytes")
    for made in (dataclasses.replace(s, timeout=5.0), copy.copy(s), copy.deepcopy(s), pickle.loads(pickle.dumps(s))):
        assert not made.given("deadline") and made.budgets.given("rows") and not made.budgets.given("work")


def test_a_default_reads_as_an_ordinary_number():
    b = Budgets()
    assert repr(b.reply_bytes) == "67108864" and "reply_bytes=67108864" in repr(b)
    assert json.dumps(dataclasses.asdict(b)) == json.dumps({n: int(getattr(b, n)) for n in LIMITS})
    assert repr(RunSettings().deadline) == "300.0" and type(b.rows + 0) is int


def test_settings_that_differ_only_in_what_was_given_are_not_equal():
    left, given = Budgets(), Budgets(reply_bytes=int(Budgets().reply_bytes))
    assert left.reply_bytes == given.reply_bytes and left != given and len({left, given, Budgets()}) == 2
    assert left == Budgets() and hash(left) == hash(Budgets()) and given == Budgets(reply_bytes=64 * 1024 * 1024)
    assert RunSettings(budgets=left) != RunSettings(budgets=given)
    assert RunSettings(deadline=300.0) != RunSettings() == RunSettings(retries=RunSettings().retries)
    assert Budgets() != 5 and RunSettings() != Budgets()


def test_a_timeout_longer_than_the_default_deadline_gives_no_deadline():
    slow = RunSettings(timeout=600.0)
    assert not slow.given("deadline")
    back = dataclasses.replace(slow, timeout=30.0)
    assert not back.given("deadline") and back == RunSettings()


def test_a_given_deadline_shorter_than_the_timeout_is_refused():
    with pytest.raises(QueryError, match="cannot be shorter than timeout"):
        RunSettings(timeout=600.0, deadline=300.0)


@pytest.mark.parametrize("settings, name", [(Budgets(), "deadline"), (RunSettings(), "rows"), (RunSettings(), "timeout")])
def test_only_a_limit_can_be_asked_about(settings, name):
    with pytest.raises(ValueError):
        settings.given(name)


def test_the_helper_gives_no_deadline():
    from cendat.helper import CenDatHelper

    made = CenDatHelper._settings(25, 3, 600.0)
    assert made.timeout == 600.0 and not made.given("deadline")


def test_a_default_carried_into_another_field_is_given_there():
    """It is a number somebody chose for that field."""
    d = Budgets()
    moved = Budgets(reply_bytes=d.bytes_in_flight, rows=d.partitions)
    assert moved.given("reply_bytes") and moved.given("rows") and not moved.given("bytes_in_flight")
    assert moved == Budgets(reply_bytes=int(d.bytes_in_flight), rows=int(d.partitions)) and hash(moved) == hash(dataclasses.replace(moved))
    back = dataclasses.replace(moved, reply_bytes=Budgets().reply_bytes)
    assert not back.given("reply_bytes")
    assert RunSettings(timeout=20.0, deadline=type(RunSettings().deadline)(25.0)).given("deadline")


def test_the_default_passed_through_is_still_the_default():
    d = Budgets()
    assert not Budgets(reply_bytes=min(d.reply_bytes, 10**9)).given("reply_bytes")  # the very number there was
    assert Budgets(reply_bytes=min(d.reply_bytes, 10**6)).given("reply_bytes")


def test_a_default_deadline_raised_to_the_timeout_is_nobodys():
    """The engine allows the longer time and stores no number of its own."""
    from cendat.engine.attempts import time_allowed

    slow = RunSettings(timeout=600.0)
    assert slow.deadline == RunSettings().deadline and not slow.given("deadline") and time_allowed(slow) == 600.0
