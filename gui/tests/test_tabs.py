"""The context and the tabs without a display: lifecycle cases on the test
kit's engine, held at gates; the window's thread is the test's, draining by
hand as the window's wake-ups would."""

import json
import threading
import time

import pytest

from cendat.contracts import RunState
from cendat.engine import Credential
from cendat.testing import TEST_KEY, Fatal, Gate, ReferenceEngine, Scenario, Stall, county_case

from cendat_gui import context as context_module
from cendat_gui.context import MemoryKeychain
from cendat_gui.tabs import CANCELLED, COMPLETE, INCOMPLETE, INTERRUPTED, RUNNING, NeedKey

BOUND = 15.0


def accept_test_key(credential):
    return credential.same_as(Credential(TEST_KEY))


def make_context(root, scenario, *, keyed=True, backend=None):
    return context_module.create(
        root,
        engine_factory=lambda settings: ReferenceEngine(scenario, Credential(TEST_KEY) if keyed else None,
                                                        settings=settings),
        check_key=accept_test_key,
        keychain_backend=backend or MemoryKeychain(),
        engine_keyed=keyed,
    )


@pytest.fixture
def contexts():
    made = []

    def make(root, scenario, **kwargs):
        ctx = make_context(root, scenario, **kwargs)
        made.append(ctx)
        return ctx

    yield make
    for ctx in made:
        ctx.close(timeout=5)


def pump(ctx, predicate, timeout=BOUND):
    """Drain as the window's wake-ups would, until ``predicate()``."""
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


def session_document(root):
    return json.loads((root / "session.json").read_text(encoding="utf-8"))


def restored(ctx):
    """The context as the window leaves it at start: its session restored
    (nothing writes the session before that)."""
    ctx.tabs.restore()
    pump(ctx, lambda: ctx.tabs.restored)
    return ctx


def start(ctx, tab):
    """Run the tab once the check of its query has come back (Run waits
    for it)."""
    pump(ctx, lambda: not tab.pane.checking)
    ctx.tabs.run(tab)


def settled(ctx, tab):
    return lambda: not tab.running and not tab.controller.jobs() and tab.archive is not None


def run_to_end(ctx, tab):
    start(ctx, tab)
    pump(ctx, settled(ctx, tab))


def test_a_tab_is_in_the_session_from_the_moment_it_is_opened_and_survives_a_kill(tmp_path, contexts):
    case = county_case()
    first = contexts(tmp_path, Scenario(case))
    restored(first)
    tab = first.tabs.open(case.query, "Counties")
    assert first.session_writer.flush(BOUND)
    assert [t["id"] for t in session_document(tmp_path)["tabs"]] == [tab.id]
    # The process is "killed": the first context is never closed before the
    # next start reads the same folder.
    second = contexts(tmp_path, Scenario(case))
    second.tabs.restore()
    pump(second, lambda: second.tabs.restored)
    (back,) = second.tabs.tabs
    assert back.id == tab.id and back.name == "Counties"
    assert back.query.digest() == case.query.digest()


def test_a_run_saves_the_tabs_archive_and_a_relaunch_loads_it_lazily(tmp_path, contexts):
    case = county_case()
    ctx = contexts(tmp_path, Scenario(case))
    restored(ctx)
    tab = ctx.tabs.open(case.query, "Counties")
    run_to_end(ctx, tab)
    assert tab.badge == COMPLETE and tab.facts.rows == 8
    assert (tmp_path / "session" / tab.id / "archive" / "manifest.json").exists()
    assert ctx.session_writer.flush(BOUND)
    assert session_document(tmp_path)["tabs"][0]["archive"] == case.query.digest()
    ctx.close()

    again = contexts(tmp_path, Scenario(case))
    again.tabs.restore()
    pump(again, lambda: again.tabs.restored)
    (back,) = again.tabs.tabs
    assert back.badge == COMPLETE and not back.has_result  # not loaded until shown
    assert again.tabs.ensure_loaded(back)
    pump(again, lambda: back.has_result)
    assert back.facts.rows == 8 and back.controller.result.view().n_rows == 8
    assert not back.stale


def test_a_second_run_replaces_the_archive_only_once_the_new_one_is_on_disk(tmp_path, contexts):
    case = county_case()
    ctx = contexts(tmp_path, Scenario(case))
    tab = ctx.tabs.open(case.query, "Counties")
    run_to_end(ctx, tab)
    first_manifest = (tmp_path / "session" / tab.id / "archive" / "manifest.json").read_bytes()
    tab.archive = None
    run_to_end(ctx, tab)
    second = (tmp_path / "session" / tab.id / "archive" / "manifest.json").read_bytes()
    assert second != first_manifest  # a new run's archive
    assert sorted(p.name for p in (tmp_path / "session" / tab.id).iterdir()) == ["archive"]  # nothing left beside it


def test_cancel_keeps_the_partial_result_and_saves_it(tmp_path, contexts):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    ctx = contexts(tmp_path, Scenario(case))
    tab = ctx.tabs.open(case.query, "Counties")
    try:
        start(ctx, tab)
        assert tab.badge == RUNNING
        assert gate.wait_entered(BOUND)
        ctx.tabs.cancel(tab)
        pump(ctx, settled(ctx, tab))
    finally:
        gate.release()
    assert tab.badge == CANCELLED and tab.facts.rows == 3 and not tab.facts.complete
    assert "Cancelled" in tab.message


def test_an_incomplete_result_offers_retry_and_retry_completes_it(tmp_path, contexts):
    case = county_case()
    case.on("data", Fatal(), where={"state": "44"})
    ctx = contexts(tmp_path, Scenario(case))
    tab = ctx.tabs.open(case.query, "Counties")
    run_to_end(ctx, tab)
    assert tab.badge == INCOMPLETE and tab.can_retry and tab.facts.missing
    tab.archive = None
    assert ctx.tabs.retry(tab)
    pump(ctx, settled(ctx, tab))
    assert tab.badge == COMPLETE and tab.facts.rows == 8 and not tab.can_retry


def test_a_run_without_a_key_asks_for_one(tmp_path, contexts):
    case = county_case()
    ctx = contexts(tmp_path, Scenario(case), keyed=False)
    tab = ctx.tabs.open(case.query)
    with pytest.raises(NeedKey):
        start(ctx, tab)
    assert not tab.running


def test_a_job_finishing_after_its_tab_has_gone(tmp_path, contexts):
    """A restored tab's result is being loaded when the tab is closed: the
    load's end is never delivered to the tab, and the result is closed."""
    case = county_case()
    ctx = contexts(tmp_path, Scenario(case))
    run_to_end(ctx, ctx.tabs.open(case.query, "Counties"))
    ctx.close()

    again = contexts(tmp_path, Scenario(case))
    entered, release = threading.Event(), threading.Event()
    loaded = []
    real_open = again.session.open_result

    def held_open(restored):
        entered.set()
        release.wait(BOUND)
        value = real_open(restored)
        loaded.append(value[0])
        return value

    again.session.open_result = held_open
    again.tabs.restore()
    pump(again, lambda: again.tabs.restored)
    (back,) = again.tabs.tabs
    again.tabs.ensure_loaded(back)
    assert entered.wait(BOUND)
    again.tabs.close(back)
    release.set()
    pump(again, lambda: loaded and loaded[0].closed)
    assert not back.has_result


def test_a_run_that_ends_while_its_tab_is_being_closed(tmp_path, contexts):
    """The tab has an archive from a first run; a second run is held when
    the tab is closed. The tab leaves the session at once; the run ends
    (cancelled) while the close is under way; its result is closed and the
    tab's folder is deleted only after that."""
    gate = Gate("held", safety_net=False)
    case = county_case()
    ctx = contexts(tmp_path, Scenario(case))
    restored(ctx)
    tab = ctx.tabs.open(case.query, "Counties")
    run_to_end(ctx, tab)
    folder = tmp_path / "session" / tab.id
    assert folder.is_dir()
    case.on("data", Stall(gate), where={"state": "44"})
    start(ctx, tab)
    assert gate.wait_entered(BOUND)
    # The engine's send can reach the gate before the controller has the
    # run's handle (it is handed over from the executor): wait for it.
    pump(ctx, lambda: tab.controller.run is not None)
    run = tab.controller.run
    try:
        job = ctx.tabs.close(tab)
        assert tab not in ctx.tabs.tabs
        assert ctx.session_writer.flush(BOUND)
        assert session_document(tmp_path)["tabs"] == []  # out of the session at once
        assert job.done.wait(BOUND) and job.outcome.ok
    finally:
        gate.release()
    assert run.state == RunState.CANCELLED
    assert not folder.exists()
    assert pump(ctx, lambda: run.result(timeout=0).closed)
    ctx.jobs.drain()


def test_restore_with_a_damaged_archive_keeps_the_query_and_says_so(tmp_path, contexts):
    case = county_case()
    ctx = contexts(tmp_path, Scenario(case))
    tab = ctx.tabs.open(case.query, "Counties")
    run_to_end(ctx, tab)
    ctx.close()
    archive = tmp_path / "session" / tab.id / "archive"
    victim = max((p for p in archive.rglob("*") if p.is_file() and p.name != "manifest.json"),
                 key=lambda p: p.stat().st_size)
    data = bytearray(victim.read_bytes())
    data[len(data) // 2] ^= 0xFF  # same length: only the full load sees it
    victim.write_bytes(bytes(data))

    again = contexts(tmp_path, Scenario(case))
    again.tabs.restore()
    pump(again, lambda: again.tabs.restored)
    (back,) = again.tabs.tabs
    assert back.query.digest() == case.query.digest()
    again.tabs.ensure_loaded(back)
    pump(again, lambda: not back.loading)
    assert not back.has_result
    assert "could not be read" in back.message


def test_restore_with_a_missing_archive_file(tmp_path, contexts):
    case = county_case()
    ctx = contexts(tmp_path, Scenario(case))
    restored(ctx)
    tab = ctx.tabs.open(case.query, "Counties")
    run_to_end(ctx, tab)
    ctx.close()
    archive = tmp_path / "session" / tab.id / "archive"
    victim = next(p for p in archive.rglob("*") if p.is_file() and p.name != "manifest.json")
    victim.unlink()
    again = contexts(tmp_path, Scenario(case))
    again.tabs.restore()
    pump(again, lambda: again.tabs.restored)
    (back,) = again.tabs.tabs
    assert back.query is not None and back.restored is None
    assert "could not be read" in back.message


def test_quit_with_a_run_active_comes_back_interrupted(tmp_path, contexts):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate, ignore_cancel=True), where={"state": "44"})
    ctx = contexts(tmp_path, Scenario(case))
    restored(ctx)
    tab = ctx.tabs.open(case.query, "Counties")
    start(ctx, tab)
    assert gate.wait_entered(BOUND)
    try:
        ctx.close(timeout=0.2)  # the held send outlasts the engine's limit
    finally:
        gate.release()
    again = contexts(tmp_path, Scenario(case))
    again.tabs.restore()
    pump(again, lambda: again.tabs.restored)
    (back,) = again.tabs.tabs
    assert back.badge == INTERRUPTED and "Run it again" in back.message


def test_close_is_safe_twice_and_stops_everything(tmp_path, contexts):
    case = county_case()
    ctx = contexts(tmp_path, Scenario(case))
    entered, release = threading.Event(), threading.Event()
    seen = []
    ctx.jobs.submit("held", lambda token: (entered.set(), release.wait(BOUND)), seen.append)
    assert entered.wait(BOUND)
    ctx.close()
    release.set()
    assert ctx.close() == ()
    ctx.jobs.drain()
    assert seen == []
    assert ctx.jobs.closed


def test_two_tabs_run_at_once_through_one_engine(tmp_path, contexts):
    gate = Gate("held", safety_net=False)
    a = county_case({"10": ["001", "003"]}, name="a")
    b = county_case({"44": ["001", "003", "005"]}, name="b")
    b.on("data", Stall(gate), where={"state": "44"})
    ctx = contexts(tmp_path, Scenario(a, b))
    tab_a = ctx.tabs.open(a.query, "A")
    tab_b = ctx.tabs.open(b.query, "B")
    try:
        start(ctx, tab_b)
        assert gate.wait_entered(BOUND)
        start(ctx, tab_a)
        pump(ctx, settled(ctx, tab_a))
        assert tab_a.badge == COMPLETE and tab_b.running
    finally:
        gate.release()
    pump(ctx, settled(ctx, tab_b))
    assert tab_b.badge == COMPLETE and tab_b.controller.last_state == RunState.COMPLETED


# --------------------------------------------------------------------------
# What is missing, in the user's terms
# --------------------------------------------------------------------------


def test_what_is_missing_names_the_places_and_says_why(tmp_path, contexts):
    from cendat.testing import Retryable

    from cendat_gui.errors import FAILURE_FALLBACK, failure_text

    codes = {"12": ["001", "003"], "13": ["001", "003", "005", "007", "009"]}
    case = county_case(codes, codes=codes)
    case.on("data", Fatal(), where={"state": "13"})
    case.on("data", *[Retryable() for _ in range(6)], where={"state": "12"})
    ctx = contexts(tmp_path, Scenario(case))
    tab = ctx.tabs.open(case.query, "Counties")
    run_to_end(ctx, tab)
    lines = tab.facts.missing
    assert lines == (
        "acs/acs5 2023, counties 001, 003 in state 12: data missing, because the Census API had a server error each "
        "time it was asked.",
        "acs/acs5 2023, counties 001, 003, 005 and 2 more in state 13: data missing, because the Census API answered "
        "with an error.",
    )
    assert not any("error_object" in line or "server_error" in line for line in lines)
    assert failure_text("a_kind_nobody_knows") == FAILURE_FALLBACK == "it did not arrive"


def test_places_are_said_for_every_kind_of_path():
    from cendat.contracts import ALL

    from cendat_gui.tabs import places_text

    assert places_text("county", (("state", "13"),), ALL) == "counties in state 13"
    assert places_text("tract", (("state", "44"), ("county", "007")), ALL) == "tracts in county 007 in state 44"
    assert places_text("state", (), ("01", "02", "04", "05")) == "states 01, 02, 04 and 1 more"
    assert places_text("zcta", (), ALL) == "areas at the zcta level"


def _service_context(root):
    from cendat.engine import create_engine
    from cendat.testing.fake_api import FakeCensusAPI
    from cendat.testing.transport import FakeTransport
    from cendat.testing.world import World

    return context_module.create(
        root, engine_factory=lambda settings: create_engine(Credential(TEST_KEY), settings=settings,
                                                            transport=FakeTransport(FakeCensusAPI(World()))),
        check_key=accept_test_key, keychain_backend=MemoryKeychain(), engine_keyed=True)


def test_run_is_refused_with_the_reason_when_the_draft_does_not_compile_or_its_check_found_issues(tmp_path):
    from cendat_gui.draft.model import Draft, LevelChoice
    from cendat_gui.draft.tabdraft import CLEAN, ISSUES

    ctx = _service_context(tmp_path)
    try:
        tab = ctx.tabs.open()
        ctx.tabs.choose(tab, None)
        assert ctx.tabs.run(tab) is False and not tab.running
        assert tab.message == "This query cannot run yet: Choose a product."
        county = LevelChoice("county", ("state",), "050")
        bad = Draft(dataset="acs/acs5", vintages=(2023,), levels=(county,), variables=("B99999_001E",)).add_state("10")
        ctx.tabs.edit_draft(tab, bad)
        pump(ctx, lambda: tab.pane.check.status == ISSUES)
        assert tab.query is not None  # it compiles; the engine's check found a problem
        assert ctx.tabs.run(tab) is False and not tab.running
        assert tab.message.startswith("This query cannot run yet: B99999_001E")
        ctx.tabs.edit_draft(tab, bad.remove_variable("B99999_001E").add_variable("B01001_001E"))
        pump(ctx, lambda: tab.pane.check.status == CLEAN)
        assert ctx.tabs.run(tab) is True
        pump(ctx, lambda: not tab.running)
    finally:
        ctx.close(timeout=5)


# --------------------------------------------------------------------------
# Run waits for the check of the query it would run
# --------------------------------------------------------------------------


class CheckAtAGate:
    """The engine, with ``check`` held at a gate (and, when ``fail`` is
    set, failing as a check that could not read the metadata)."""

    def __init__(self, engine):
        self.engine = engine
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()
        self.fail = None

    def check(self, query, **kwargs):
        self.entered.set()
        assert self.gate.wait(BOUND)
        if self.fail is not None:
            raise self.fail
        return self.engine.check(query, **kwargs)

    def __getattr__(self, name):
        return getattr(self.engine, name)


def _gated_service_context(root):
    from cendat.engine import create_engine
    from cendat.testing.fake_api import FakeCensusAPI
    from cendat.testing.transport import FakeTransport
    from cendat.testing.world import World

    return context_module.create(
        root, engine_factory=lambda settings: CheckAtAGate(create_engine(
            Credential(TEST_KEY), settings=settings, transport=FakeTransport(FakeCensusAPI(World())))),
        check_key=accept_test_key, keychain_backend=MemoryKeychain(), engine_keyed=True)


def _drafts():
    from cendat_gui.draft.model import Draft, LevelChoice

    county = LevelChoice("county", ("state",), "050")

    def draft(*variables, vintages=(2023,)):
        return Draft(dataset="acs/acs5", vintages=vintages, levels=(county,), variables=variables).add_state("10")

    return {
        "clean": draft("B01001_001E"),
        "issue": draft("B99999_001E"),
        "gap": draft("B01001_003E", vintages=(2022, 2023)),  # not published for 2022
    }


@pytest.mark.parametrize("kind", ["clean", "issue", "gap"])
def test_run_before_during_and_after_the_check_has_one_outcome(tmp_path, kind):
    from cendat_gui.draft.tabdraft import CHECKING

    ctx = _gated_service_context(tmp_path)
    try:
        engine = ctx.engine
        tab = ctx.tabs.open()
        ctx.tabs.choose(tab, None)
        pump(ctx, lambda: True)
        engine.gate.clear()
        engine.entered.clear()
        ctx.tabs.edit_draft(tab, _drafts()[kind])
        pump(ctx, lambda: tab.query is not None)
        # Before the check has started (queued, or just started): Run waits.
        assert tab.pane.checking
        assert ctx.tabs.run(tab) is False and not tab.running
        assert tab.message == f"This query cannot run yet: {CHECKING}."
        assert engine.entered.wait(BOUND)
        # During it: the same.
        assert ctx.tabs.run(tab) is False and not tab.running and tab.pane.checking
        engine.gate.set()
        pump(ctx, lambda: not tab.pane.checking and tab.pane.check.status != "running")
        # After it: what the check found decides, once.
        ran = ctx.tabs.run(tab)
        if kind == "issue":
            assert ran is False and tab.message.startswith("This query cannot run yet: B99999_001E")
            return
        assert ran is True
        pump(ctx, lambda: not tab.running and tab.controller.last_state is not None)
        assert tab.controller.last_state == RunState.COMPLETED
        if kind == "gap":
            assert tab.pane.compiled.kept  # kept where available, not refused by the engine
            vintages = {t.product.vintage for t in tab.controller.query.targets
                        if "B01001_003E" in getattr(t.measures, "names", ())}
            assert vintages == {2023}
    finally:
        engine.gate.set()
        ctx.close(timeout=5)


def test_a_check_that_could_not_read_the_metadata_lets_run_go_as_compiled(tmp_path):
    from cendat.contracts import Issue, MetadataUnavailableError

    ctx = _gated_service_context(tmp_path)
    try:
        engine = ctx.engine
        engine.fail = MetadataUnavailableError(Issue(code="metadata.unavailable", message="No metadata today."))
        tab = ctx.tabs.open()
        ctx.tabs.choose(tab, None)
        ctx.tabs.edit_draft(tab, _drafts()["clean"])
        pump(ctx, lambda: tab.pane.check.status == "failed")
        assert not tab.pane.checking and tab.pane.can_run
        engine.fail = None
        assert ctx.tabs.run(tab) is True
        pump(ctx, lambda: not tab.running and tab.controller.last_state is not None)
        assert tab.controller.last_state == RunState.COMPLETED
    finally:
        ctx.close(timeout=5)


def test_a_query_loaded_from_a_sample_is_checked_at_once_and_run_waits_for_it(tmp_path):
    case = county_case()
    ctx = make_context(tmp_path, Scenario(case))
    try:
        tab = ctx.tabs.open(case.query, "Loaded")
        assert tab.pane.checking  # the check started on load
        assert ctx.tabs.run(tab) is False and not tab.running
        pump(ctx, lambda: not tab.pane.checking)
        assert ctx.tabs.run(tab) is True
        pump(ctx, settled(ctx, tab))
    finally:
        ctx.close(timeout=5)


def test_nothing_writes_the_session_before_it_has_been_restored(tmp_path, contexts):
    case = county_case()
    first = restored(contexts(tmp_path, Scenario(case)))
    a = first.tabs.open(case.query, "A")
    b = first.tabs.open(case.query, "B")
    first.close(timeout=5)
    before = (tmp_path / "session.json").read_bytes()
    assert [t["id"] for t in session_document(tmp_path)["tabs"]] == [a.id, b.id]

    # Made over that session and closed at once, without restoring.
    contexts(tmp_path, Scenario(case)).close(timeout=5)
    assert (tmp_path / "session.json").read_bytes() == before
    # A tab opened before the restore has finished, then closing: the same.
    early = contexts(tmp_path, Scenario(case))
    early.tabs.open(case.query, "Early")
    early.close(timeout=5)
    assert (tmp_path / "session.json").read_bytes() == before

    # Restored, the two tabs are there, and a tab opened before the restore
    # ended is kept beside them once the restore writes the session.
    last = contexts(tmp_path, Scenario(case))
    kept = last.tabs.open(case.query, "Opened while restoring")
    restored(last)
    assert {t.name for t in last.tabs.tabs} == {"A", "B", "Opened while restoring"}
    assert last.session_writer.flush(BOUND)
    assert kept.id in [t["id"] for t in session_document(tmp_path)["tabs"]]
