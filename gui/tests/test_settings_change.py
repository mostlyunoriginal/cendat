"""What a change of a setting does, decided by the context, without a
display: in force where the app applies it, saved one save at a time with
the newest state last, a refused value never in force, a failed save said,
the defaults put back without the key, what opens at start, and a new
query's options. The window's thread is the test's, draining by hand."""

import json
import threading
import time
from dataclasses import replace

import pytest

from cendat.engine import Credential
from cendat.testing import TEST_KEY, Gate, ReferenceEngine, Scenario, Stall, county_case

from cendat_gui import context as context_module
from cendat_gui.context import (
    REQUESTS_IN_FLIGHT_BOUNDS,
    RETRIES_BOUNDS,
    SHOWN_SETTINGS,
    MemoryKeychain,
    shown_defaults,
    with_setting,
)
from cendat_gui.jobs import Owner
from cendat_gui.keychain import ACCOUNT, SERVICE
from cendat_gui.store import StoreError
from cendat_gui.store.key import KEYCHAIN, NONE
from cendat_gui.store.settings import MapDefaults, Settings

BOUND = 15.0
#: A made-up key, well formed (40 letters and digits): never the kit's.
MADE_UP_KEY = "Mk3" * 13 + "Q"


class StartRecorder:
    """The kit's engine, with the run settings of every start kept and the
    thread of every credential change."""

    def __init__(self, engine):
        self.engine = engine
        self.started = []
        self.credentials = []

    def start(self, what, **kwargs):
        self.started.append(kwargs.get("settings"))
        return self.engine.start(what, **kwargs)

    def set_credential(self, credential):
        self.credentials.append((credential, threading.current_thread()))
        self.engine.set_credential(credential)

    def __getattr__(self, name):
        return getattr(self.engine, name)


def make(root, scenario, *, backend=None, keyed=True):
    return context_module.create(
        root,
        engine_factory=lambda settings: StartRecorder(
            ReferenceEngine(scenario, Credential(TEST_KEY) if keyed else None, settings=settings)),
        check_key=lambda credential: credential.same_as(Credential(TEST_KEY)),
        keychain_backend=backend or MemoryKeychain(),
        engine_keyed=keyed,
    )


@pytest.fixture
def contexts():
    made = []

    def build(root, scenario=None, **kwargs):
        ctx = make(root, scenario or Scenario(county_case()), **kwargs)
        made.append(ctx)
        return ctx

    yield build
    for ctx in made:
        ctx.close(timeout=5)


def pump(ctx, predicate, timeout=BOUND):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ctx.jobs.drain()
        for tab in list(ctx.tabs.tabs):
            ctx.tabs.drain(tab)
        if predicate():
            return True
        time.sleep(0.005)
    ctx.jobs.drain()
    assert predicate(), "condition not reached in time"
    return True


def saved_file(root):
    return json.loads((root / "settings.json").read_text(encoding="utf-8"))


def start(ctx, tab):
    """Run the tab once the check of its query has come back (Run waits
    for it)."""
    pump(ctx, lambda: not tab.pane.checking)
    ctx.tabs.run(tab)


def settled(tab):
    return lambda: not tab.running and not tab.controller.jobs() and tab.archive is not None


# --------------------------------------------------------------------------
# The bounds and the refusals are the settings record's own
# --------------------------------------------------------------------------


def test_the_bounds_shown_are_the_records_bounds():
    for name, (low, high) in (("requests_in_flight", REQUESTS_IN_FLIGHT_BOUNDS),
                              ("retries_per_request", RETRIES_BOUNDS)):
        Settings(**{name: low})
        Settings(**{name: high})
        for outside in (low - 1, high + 1):
            with pytest.raises(ValueError):
                Settings(**{name: outside})


def test_a_refused_value_says_why_in_words_and_never_quotes_the_value():
    settings = Settings()
    with pytest.raises(ValueError) as caught:
        with_setting(settings, "retries_per_request", 11)
    assert str(caught.value) == "The retries per request (0 to 10) setting is out of range."
    with pytest.raises(ValueError) as caught:
        with_setting(settings, "appearance", "<b>" + MADE_UP_KEY)
    assert MADE_UP_KEY not in str(caught.value) and "<b>" not in str(caught.value)
    with pytest.raises(ValueError):
        with_setting(settings, "library_location", "/elsewhere")  # not one shown: never changed here
    assert with_setting(settings, "headers", "identifiers").headers == "identifiers"


def test_restoring_defaults_touches_only_the_settings_shown(tmp_path):
    kept = Settings(library_location=str(tmp_path.resolve()), large_result_bytes=2_000_000, cleanup_after_days=7,
                    map=MapDefaults(classes=7))
    changed = replace(kept, requests_in_flight=4, retries_per_request=0, appearance="light", open_at_start="home",
                      headers="identifiers", attributes=True)
    assert all(getattr(changed, name) != getattr(Settings(), name) for name in SHOWN_SETTINGS)
    assert shown_defaults(changed) == kept


# --------------------------------------------------------------------------
# What a change applies, and when
# --------------------------------------------------------------------------


def test_retries_apply_to_runs_started_afterwards_in_every_tab_and_not_to_a_running_one(tmp_path, contexts):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    ctx = contexts(tmp_path, Scenario(case))
    pump(ctx, lambda: True)
    running = ctx.tabs.open(case.query, "Held")
    other = ctx.tabs.open(case.query, "Other")
    try:
        start(ctx, running)
        assert gate.wait_entered(BOUND)
        first = ctx.engine.started[-1]
        assert first.retries == 3
        ctx.change_settings(replace(ctx.settings, retries_per_request=7))
        assert ctx.run_settings.retries == 7
        assert first.retries == 3  # the running run's settings are those it started with
    finally:
        gate.release()
    pump(ctx, settled(running))
    start(ctx, other)
    pump(ctx, settled(other))
    assert ctx.engine.started[-1].retries == 7  # a tab open before the change
    later = ctx.tabs.open(case.query, "Later")
    start(ctx, later)
    pump(ctx, settled(later))
    assert ctx.engine.started[-1].retries == 7  # a tab opened after it
    pump(ctx, lambda: not ctx.saving_settings)
    assert saved_file(tmp_path)["retries_per_request"] == 7


def test_the_limit_is_saved_and_waits_for_the_next_start(tmp_path, contexts):
    ctx = contexts(tmp_path)
    in_use = ctx.limit_in_use()
    assert not ctx.limit_waits_for_restart()
    ctx.change_settings(replace(ctx.settings, requests_in_flight=5))
    pump(ctx, lambda: not ctx.saving_settings)
    assert saved_file(tmp_path)["requests_in_flight"] == 5
    assert ctx.limit_in_use() == in_use != 5 and ctx.limit_waits_for_restart()
    ctx.close(timeout=5)
    again = contexts(tmp_path)
    assert again.limit_in_use() == 5 and not again.limit_waits_for_restart()


def test_listeners_hear_every_change_and_stop_when_asked(tmp_path, contexts):
    ctx = contexts(tmp_path)
    heard = []
    stop = ctx.listen_settings(lambda before, after: heard.append((before.headers, after.headers)))

    def broken(_before, _after):
        raise RuntimeError("a listener's own fault")

    ctx.listen_settings(broken)  # does not keep the others from hearing
    ctx.change_settings(replace(ctx.settings, headers="identifiers"))
    stop()
    ctx.change_settings(replace(ctx.settings, headers="labels"))
    assert heard == [("labels", "identifiers")]
    with pytest.raises(TypeError):
        ctx.change_settings({"headers": "labels"})


# --------------------------------------------------------------------------
# Saving: one at a time, newest last, outcomes by identity
# --------------------------------------------------------------------------


class HeldSave:
    """``save_settings`` held at a gate, with the thread of every save."""

    def __init__(self, real, fail=None):
        self.real = real
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.threads = []
        self.written = []
        self.fail = fail

    def __call__(self, path, settings, guard, **kwargs):
        self.threads.append(threading.current_thread())
        self.entered.set()
        assert self.gate.wait(BOUND)
        if self.fail is not None:
            raise self.fail
        self.real(path, settings, guard, **kwargs)
        self.written.append(settings)


def test_saves_are_one_at_a_time_and_the_newest_state_is_written_last(tmp_path, contexts, monkeypatch):
    held = HeldSave(context_module.save_settings)
    monkeypatch.setattr(context_module, "save_settings", held)
    ctx = contexts(tmp_path)
    told = []
    ctx.change_settings(replace(ctx.settings, retries_per_request=1), lambda o: told.append(("a", o.ok)))
    assert held.entered.wait(BOUND)
    ctx.change_settings(replace(ctx.settings, retries_per_request=2), lambda o: told.append(("b", o.ok)))
    ctx.change_settings(replace(ctx.settings, retries_per_request=4), lambda o: told.append(("c", o.ok)))
    assert ctx.settings_saves == 1 and ctx.saving_settings  # the later two wait for the one under way
    held.gate.set()
    pump(ctx, lambda: not ctx.saving_settings)
    assert [s.retries_per_request for s in held.written] == [1, 4]  # the middle state is never written
    assert saved_file(tmp_path)["retries_per_request"] == 4 and ctx.settings_saved.retries_per_request == 4
    assert told == [("a", True), ("b", True), ("c", True)]  # each told once, by the save that wrote the newest
    assert threading.main_thread() not in held.threads


def test_a_closed_owner_is_told_nothing_and_the_save_still_happens(tmp_path, contexts, monkeypatch):
    held = HeldSave(context_module.save_settings)
    monkeypatch.setattr(context_module, "save_settings", held)
    ctx = contexts(tmp_path)
    owner = Owner("a dialog")
    told = []
    ctx.change_settings(replace(ctx.settings, headers="identifiers"), told.append, owner=owner)
    assert held.entered.wait(BOUND)
    owner.close()
    held.gate.set()
    pump(ctx, lambda: not ctx.saving_settings)
    assert told == [] and saved_file(tmp_path)["headers"] == "identifiers"


def test_a_failed_save_leaves_the_change_in_force_and_says_why(tmp_path, contexts, monkeypatch):
    held = HeldSave(context_module.save_settings,
                    fail=StoreError("The settings file could not be written (the disk is full).", code="write"))
    held.gate.set()
    monkeypatch.setattr(context_module, "save_settings", held)
    ctx = contexts(tmp_path)
    told = []
    ctx.change_settings(replace(ctx.settings, retries_per_request=9), told.append)
    pump(ctx, lambda: told)
    assert told[0].error is not None and not told[0].ok
    assert ctx.settings.retries_per_request == 9 and ctx.run_settings.retries == 9  # in force for this session
    assert ctx.settings_saved.retries_per_request == 3  # not what the file holds
    assert ctx.settings_problem == "The settings file could not be written (the disk is full)."
    assert not (tmp_path / "settings.json").exists()
    held.fail = None
    ctx.change_settings(replace(ctx.settings, retries_per_request=8), told.append)
    pump(ctx, lambda: len(told) == 2)
    assert told[1].ok and ctx.settings_problem is None and saved_file(tmp_path)["retries_per_request"] == 8


def test_restore_defaults_keeps_the_key_and_the_settings_not_shown(tmp_path, contexts):
    backend = MemoryKeychain()
    backend.set_password(SERVICE, ACCOUNT, MADE_UP_KEY)
    (tmp_path / "settings.json").write_text(json.dumps(
        {"schema": 1, "requests_in_flight": 4, "headers": "identifiers", "attributes": True,
         "cleanup_after_days": 9, "map": {"classes": 6}}), encoding="utf-8")
    ctx = contexts(tmp_path, backend=backend)
    ctx.load_key()
    pump(ctx, lambda: ctx.keys.where == KEYCHAIN)
    ctx.restore_default_settings()
    pump(ctx, lambda: not ctx.saving_settings)
    document = saved_file(tmp_path)
    assert (document["requests_in_flight"], document["headers"], document["attributes"]) == (32, "labels", False)
    assert document["cleanup_after_days"] == 9 and document["map"]["classes"] == 6
    assert ctx.keys.where == KEYCHAIN and backend.get_password(SERVICE, ACCOUNT) == MADE_UP_KEY
    assert MADE_UP_KEY not in (tmp_path / "settings.json").read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# The key: its last outcome kept in words; removal through the provider
# --------------------------------------------------------------------------


def test_removing_the_key_goes_through_the_provider_then_the_engine(tmp_path, contexts):
    backend = MemoryKeychain()
    backend.set_password(SERVICE, ACCOUNT, MADE_UP_KEY)
    ctx = contexts(tmp_path, backend=backend, keyed=False)
    ctx.load_key()
    pump(ctx, lambda: ctx.key_outcome is not None and ctx.engine.credentials)
    assert ctx.key_outcome.kind == "loaded" and ctx.keys.where == KEYCHAIN
    told = []
    ctx.remove_key(told.append)
    pump(ctx, lambda: told)
    assert told[0].ok and told[0].value.kind == "deleted" and ctx.key_outcome.kind == "deleted"
    assert ctx.keys.where == NONE and backend.get_password(SERVICE, ACCOUNT) is None
    assert ctx.engine.credentials[-1][0] is None  # runs started afterwards have no key
    assert all(thread is not threading.main_thread() for _c, thread in ctx.engine.credentials)
    assert not ctx.has_key()
    assert MADE_UP_KEY not in repr(ctx.key_outcome)


def test_a_removal_finishes_when_its_owner_has_gone(tmp_path, contexts):
    backend = MemoryKeychain()
    backend.set_password(SERVICE, ACCOUNT, MADE_UP_KEY)
    ctx = contexts(tmp_path, backend=backend, keyed=False)
    ctx.load_key()
    pump(ctx, lambda: ctx.keys.where == KEYCHAIN and ctx.engine.credentials)
    owner = Owner("closed dialog")
    owner.close()
    told = []
    ctx.remove_key(told.append, owner=owner)
    pump(ctx, lambda: ctx.key_outcome.kind == "deleted" and ctx.engine.credentials[-1][0] is None)
    assert told == [] and backend.get_password(SERVICE, ACCOUNT) is None


# --------------------------------------------------------------------------
# What opens at start; a new query's options
# --------------------------------------------------------------------------


def test_a_new_tab_at_start_keeps_every_earlier_tab_its_query_and_its_result_behind_it(tmp_path, contexts):
    case = county_case()
    ctx = contexts(tmp_path, Scenario(case))
    ctx.tabs.restore()
    pump(ctx, lambda: ctx.tabs.restored)
    ran = ctx.tabs.open(case.query, "Ran")
    start(ctx, ran)
    pump(ctx, settled(ran))
    ctx.tabs.open(case.query, "Not run")
    ctx.change_settings(replace(ctx.settings, open_at_start="home"))
    pump(ctx, lambda: not ctx.saving_settings)
    ctx.close(timeout=5)

    for starts in (1, 2, 3):  # three starts: nothing is lost, and one empty tab, not three
        again = contexts(tmp_path, Scenario(case))
        again.tabs.restore()
        pump(again, lambda: again.tabs.restored)
        names = [t.name for t in again.tabs.tabs]
        assert names == ["Ran", "Not run", "New tab"], (starts, names)
        assert again.tabs.active is again.tabs.tabs[-1] and again.tabs.active.query is None  # the new one, in front
        kept = again.tabs.tabs[0]
        assert kept.query is not None and kept.query.digest() == case.query.digest()
        assert kept.restored is not None and not kept.has_result  # its result waits until it is shown
        again.tabs.ensure_loaded(kept)
        pump(again, lambda: kept.has_result)
        assert again.tabs.tabs[1].query.digest() == case.query.digest()
        again.close(timeout=5)

    back = contexts(tmp_path, Scenario(case))
    back.tabs.restore()
    pump(back, lambda: back.tabs.restored)
    back.change_settings(replace(back.settings, open_at_start="session"))
    pump(back, lambda: not back.saving_settings)
    back.close(timeout=5)
    last = contexts(tmp_path, Scenario(case))
    last.tabs.restore()
    pump(last, lambda: last.tabs.restored)
    names = [t.name for t in last.tabs.tabs]
    assert names == ["Ran", "Not run", "New tab"]  # every tab, and no new one this time


def test_a_new_query_begins_with_the_settings_attributes_and_a_begun_one_keeps_its_own(tmp_path, contexts):
    ctx = contexts(tmp_path)
    before = ctx.tabs.open()
    ctx.tabs.choose(before, None)
    assert before.pane.draft.options.attributes is False
    ctx.change_settings(replace(ctx.settings, attributes=True))
    assert before.pane.draft.options.attributes is False  # an existing draft never changes
    tab = ctx.tabs.open()
    ctx.tabs.choose(tab, None)
    draft = tab.pane.draft
    assert draft.options.attributes is True and draft.empty  # still a new, empty query
    assert tab.pane.undo is None  # nothing to undo: the user changed nothing
    ctx.change_settings(replace(ctx.settings, attributes=False))
    assert tab.pane.draft.options.attributes is True
    case = county_case()
    ctx.change_settings(replace(ctx.settings, attributes=True))
    loaded = ctx.tabs.open(case.query, "From a file")
    assert loaded.pane.draft.options.attributes is case.query.options.attributes  # a query's own options


# --------------------------------------------------------------------------
# Closing writes what the last save did not
# --------------------------------------------------------------------------


def test_a_change_made_just_before_closing_is_in_the_file(tmp_path, contexts):
    ctx = contexts(tmp_path)
    ctx.change_settings(replace(ctx.settings, retries_per_request=5))  # its save is only queued
    ctx.close(timeout=5)
    assert saved_file(tmp_path)["retries_per_request"] == 5


def test_a_save_under_way_at_close_is_waited_for_and_the_newest_state_written(tmp_path, contexts, monkeypatch):
    held = HeldSave(context_module.save_settings)
    monkeypatch.setattr(context_module, "save_settings", held)
    ctx = contexts(tmp_path)
    ctx.change_settings(replace(ctx.settings, retries_per_request=1))
    assert held.entered.wait(BOUND)  # the first save is running, held
    ctx.change_settings(replace(ctx.settings, retries_per_request=6))  # waits for it
    closer = threading.Thread(target=ctx.close, kwargs={"timeout": 5})
    closer.start()
    held.gate.set()
    closer.join(BOUND)
    assert not closer.is_alive()
    assert saved_file(tmp_path)["retries_per_request"] == 6
    assert [s.retries_per_request for s in held.written] == [1, 6]  # one at a time, newest last


def test_closing_with_nothing_changed_writes_nothing(tmp_path, contexts):
    ctx = contexts(tmp_path)
    ctx.close(timeout=5)
    assert not (tmp_path / "settings.json").exists()
