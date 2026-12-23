"""The window over a real engine on the test kit's fake transport,
offscreen. Every test fails on a Qt warning, an exception in a slot, or a
blocking engine call made on the window's thread (see windowkit)."""

import json
import threading

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel, QLineEdit, QPlainTextEdit  # noqa: E402

from cendat.contracts import RunState  # noqa: E402
from cendat.engine import Credential  # noqa: E402
from cendat.testing import TEST_KEY, Fatal, Gate, Scenario, Stall, county_case, large_case  # noqa: E402

from cendat_gui.context import MemoryKeychain  # noqa: E402
from cendat_gui.jobs import PAGES  # noqa: E402
from cendat_gui.results import table_panel as table_module  # noqa: E402
from cendat_gui.keychain import ACCOUNT  # noqa: E402
from cendat_gui.store.key import SESSION  # noqa: E402
from cendat_gui.tabs import CANCELLED, COMPLETE, INCOMPLETE, RUNNING  # noqa: E402
from cendat_gui.theme.apply import STATE  # noqa: E402

from .windowkit import BOUND, click_run, run_checked, UnusableKeychain, harness, qapp  # noqa: E402, F401

OTHER_KEY = "Zx9" * 10 + "Q1"  # a well-formed key the fake check refuses


def page_of(window, tab):
    return window.views[tab.id].page


def table_of(window, tab):
    return page_of(window, tab).panels["table"]


def open_query(window, ctx, case, name="Counties"):
    tab = ctx.tabs.active
    window.choose(tab, case.query, name)
    return tab


def settled(tab):
    return lambda: not tab.running and not tab.controller.jobs() and tab.archive is not None


def shown(window, tab, rows):
    return lambda: table_of(window, tab).model.rowCount() == rows and table_of(window, tab).model.view is not None


# --------------------------------------------------------------------------
# Launch, run, cancel, retry
# --------------------------------------------------------------------------


def test_launch_to_home(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    (tab,) = ctx.tabs.tabs
    view = window.views[tab.id]
    assert view.currentWidget() is view.home
    assert not view.home.guided.isEnabled() and view.home.workbench.isEnabled()
    first = lambda: view.home.recent_box.itemAt(0).widget()  # noqa: E731
    harness.pump(lambda: first() is not None and "Loading" not in first().text())
    assert "No recent queries yet" in first().text()
    assert len(view.home.sample_buttons) == len(ctx.samples)
    assert window.tabbar.count() == 1


def test_the_footer_reads_the_engines_requests_in_flight_and_their_limit(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    window.refresh_footer()
    text = window.footer_requests.text()
    assert f"0 of at most {ctx.engine.sends_limit:,} requests in flight" in text, text
    assert ctx.requests_in_flight() == (ctx.engine.sends_in_flight, ctx.engine.sends_limit) == (0, ctx.engine_limit)


def test_open_a_sample_and_run_to_a_complete_table(harness, tmp_path):
    case = county_case()
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case)
    page = page_of(window, tab)
    assert [c.code for c in page.query_pane.fields["product"].specs] == ["acs/acs5"]
    click_run(harness, page)
    assert tab.running and page.cancel_button.isVisible()
    harness.pump(settled(tab))
    harness.pump(shown(window, tab, 8))
    assert tab.badge == COMPLETE
    assert table_of(window, tab).model.rowCount() == tab.facts.rows == tab.controller.result.view().n_rows
    assert not table_of(window, tab).notice.isVisible()
    log = page.panels["log"]
    assert log.list.count() == 0  # hidden: not drawn while the run went on
    page.show_panel("log")
    assert log.list.count() > 0


def test_run_then_cancel(harness, tmp_path):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case)
    page = page_of(window, tab)
    try:
        click_run(harness, page)
        assert gate.wait_entered(BOUND)
        page.cancel_button.click()
        # The button answers at once, before the engine's end state arrives.
        assert page.cancel_button.text() == "Cancelling…" and not page.cancel_button.isEnabled()
        assert "Cancelling…" in page.progress.line.text()
        harness.pump(settled(tab))
    finally:
        gate.release()
    harness.pump(shown(window, tab, 3))
    assert tab.badge == CANCELLED and tab.controller.last_state == RunState.CANCELLED
    assert (tmp_path / "session" / tab.id / "archive" / "manifest.json").exists()  # the partial rows are kept
    assert table_of(window, tab).notice.isVisible()


def test_an_incomplete_result_shows_the_notice_and_retry_completes_it(harness, tmp_path):
    case = county_case()
    case.on("data", Fatal(), where={"state": "44"})
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case)
    page = page_of(window, tab)
    click_run(harness, page)
    harness.pump(settled(tab))
    harness.pump(shown(window, tab, 3))
    table = table_of(window, tab)
    assert tab.badge == INCOMPLETE
    assert table.notice.isVisible() and "missing" in table.notice.text.text()
    assert page.retry_button.isVisible()
    tab.archive = None
    page.retry_button.click()
    assert tab.running and not page.retry_button.isVisible()
    harness.pump(settled(tab))
    harness.pump(shown(window, tab, 8))
    assert tab.badge == COMPLETE and not page.retry_button.isVisible() and not table.notice.isVisible()
    assert "retry" in ctx.engine.names()


def test_two_tabs_running_at_once(harness, tmp_path):
    gate = Gate("held", safety_net=False)
    a = county_case({"10": ["001", "003"]}, name="a")
    b = county_case({"44": ["001", "003", "005"]}, name="b")
    b.on("data", Stall(gate), where={"state": "44"})
    ctx, window = harness.launch(tmp_path, Scenario(a, b))
    tab_b = open_query(window, ctx, b, "B")
    tab_a = ctx.tabs.open(a.query, "A")
    try:
        run_checked(harness, window, tab_b)
        assert gate.wait_entered(BOUND)
        run_checked(harness, window, tab_a)
        harness.pump(settled(tab_a))
        assert tab_a.badge == COMPLETE and tab_b.running
        badge = window.tabbar.tabButton(window._index_of(tab_b), window.tabbar.ButtonPosition.LeftSide)
        assert badge.property("badge") == RUNNING
    finally:
        gate.release()
    harness.pump(settled(tab_b))
    assert tab_b.badge == COMPLETE


def test_closing_a_running_tab_asks_then_cancels(harness, tmp_path):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case)
    try:
        run_checked(harness, window, tab)
        assert gate.wait_entered(BOUND)
        # The engine's send can reach the gate before the controller has the
        # run's handle (it is handed over from the executor): wait for it.
        harness.pump(lambda: tab.controller.run is not None)
        run = tab.controller.run
        harness.answer = False
        window.close_tab(tab)
        assert tab in ctx.tabs.tabs and harness.answers  # asked; the answer was no
        harness.answer = True
        window.close_tab(tab)
        assert tab not in ctx.tabs.tabs and tab.id not in window.views
        harness.pump(lambda: run.state.terminal)
    finally:
        gate.release()
    assert run.state == RunState.CANCELLED
    harness.pump(lambda: not (tmp_path / "session" / tab.id).exists())


def test_quit_with_a_run_active_then_relaunch(harness, tmp_path):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case)
    try:
        run_checked(harness, window, tab)
        assert gate.wait_entered(BOUND)
        harness.answer = False
        window.close()
        assert not window.finished and harness.answers[-1][0] == "Quit"
        assert "“Counties”" in harness.answers[-1][1]  # the running tabs are named
        harness.answer = True
        window.close()
        harness.pump(lambda: window.finished, 30.0)
    finally:
        gate.release()
    assert ctx.closed and "close" in ctx.engine.names()
    document = json.loads((tmp_path / "session.json").read_text(encoding="utf-8"))
    assert document["tabs"][0]["view"]["badge"] == CANCELLED  # the partial result was kept, as cancelled

    # Relaunch: the tab comes back, and its result is loaded once it is shown.
    ctx2, window2 = harness.launch(tmp_path, Scenario(case))
    (back,) = ctx2.tabs.tabs
    assert back.id == tab.id and back.badge == CANCELLED
    harness.pump(lambda: back.has_result)
    harness.pump(shown(window2, back, 3))
    assert page_of(window2, back).retry_button.isVisible()


def test_relaunch_restores_tabs_and_loads_results_lazily(harness, tmp_path):
    a = county_case({"10": ["001", "003"]}, name="a")
    b = county_case({"44": ["001", "003", "005"]}, name="b")
    ctx, window = harness.launch(tmp_path, Scenario(a, b))
    tab_a = open_query(window, ctx, a, "A")
    run_checked(harness, window, tab_a)
    harness.pump(settled(tab_a))
    tab_b = ctx.tabs.open(b.query, "B")
    run_checked(harness, window, tab_b)
    harness.pump(settled(tab_b))
    ctx.tabs.activate(tab_a)
    harness.quit(window)

    ctx2, window2 = harness.launch(tmp_path, Scenario(a, b))
    back_a, back_b = ctx2.tabs.tabs
    assert (back_a.name, back_b.name) == ("A", "B") and ctx2.tabs.active is back_a
    harness.pump(lambda: back_a.has_result)
    assert not back_b.has_result and not back_b.loading  # not shown yet: not loaded
    ctx2.tabs.activate(back_b)
    harness.pump(lambda: back_b.has_result)
    harness.pump(shown(window2, back_b, 3))


# --------------------------------------------------------------------------
# The key dialog
# --------------------------------------------------------------------------


def _ask_for_key(harness, tmp_path, backend=None):
    case = county_case()
    ctx, window = harness.launch(tmp_path, Scenario(case), keyed=False, backend=backend)
    tab = open_query(window, ctx, case)
    click_run(harness, page_of(window, tab))
    dialog = window.key_dialog
    assert dialog is not None and dialog.isVisible() and not tab.running
    assert dialog.field.echoMode() == QLineEdit.EchoMode.Password
    return ctx, window, tab, dialog


def test_no_key_opens_the_dialog_and_a_stored_key_runs(harness, tmp_path):
    backend = MemoryKeychain()
    ctx, window, tab, dialog = _ask_for_key(harness, tmp_path, backend)
    dialog.field.setText(TEST_KEY)
    dialog.save_button.click()
    assert dialog.field.text() == ""  # cleared as soon as the provider took it
    assert dialog.busy and not dialog.save_button.isEnabled()
    harness.pump(settled(tab))
    assert not dialog.isVisible() and tab.badge == COMPLETE
    assert backend.get_password("cendat-gui", ACCOUNT) == TEST_KEY  # remembered (the fake keychain)
    assert "set_credential" in ctx.engine.names()
    _assert_key_nowhere(harness, tmp_path, window)


def test_a_refused_key_says_so(harness, tmp_path):
    ctx, window, tab, dialog = _ask_for_key(harness, tmp_path)
    dialog.field.setText(OTHER_KEY)
    dialog.save_button.click()
    harness.pump(lambda: not dialog.busy)
    assert dialog.isVisible() and dialog.notice.isVisible()
    assert "refused" in dialog.notice.text.text()
    assert not dialog.use_session.isVisible() and not ctx.has_key()
    dialog.reject()


def test_an_unavailable_keychain_offers_this_session_only(harness, tmp_path):
    ctx, window, tab, dialog = _ask_for_key(harness, tmp_path, UnusableKeychain())
    dialog.field.setText(TEST_KEY)
    dialog.save_button.click()
    harness.pump(lambda: not dialog.busy)
    assert "no system keychain" in dialog.notice.text.text()
    assert dialog.use_session.isVisible()
    dialog.use_session.click()
    harness.pump(settled(tab))
    assert ctx.keys.where == SESSION and tab.badge == COMPLETE


def test_this_session_only(harness, tmp_path):
    backend = MemoryKeychain()
    ctx, window, tab, dialog = _ask_for_key(harness, tmp_path, backend)
    dialog.session_only.setChecked(True)
    dialog.field.setText(TEST_KEY)
    dialog.save_button.click()
    harness.pump(settled(tab))
    assert ctx.keys.where == SESSION and backend.get_password("cendat-gui", ACCOUNT) is None


def _assert_key_nowhere(harness, root, window):
    """The key's text is in no widget, no file the app wrote (the session,
    its archives, the log, settings, recents), and no exception raised."""
    key = TEST_KEY.encode()
    for widget in QApplication.allWidgets():
        texts = []
        if isinstance(widget, (QLabel, QLineEdit, QAbstractButton)):
            texts.append(widget.text())
        if isinstance(widget, QPlainTextEdit):
            texts.append(widget.toPlainText())
        texts += [widget.toolTip(), widget.windowTitle()]
        assert not any(TEST_KEY in t for t in texts), widget.objectName()
    harness.quit(window)
    written = [p for p in root.rglob("*") if p.is_file()]
    assert any(p.name == "cendat-gui.log" for p in written)
    for path in written:
        assert key not in path.read_bytes(), path.name
    assert not any(TEST_KEY in str(e) for e in harness.errors)


# --------------------------------------------------------------------------
# Theme
# --------------------------------------------------------------------------


def test_theme_switch_restyles_every_window(harness, tmp_path, qapp):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    about = window.open_about()
    before = qapp.styleSheet()
    assert STATE.name == "dark"
    window.toggle_theme()
    assert STATE.name == "light" and qapp.styleSheet() != before
    assert "#ffffff" in qapp.styleSheet()  # the light surface
    assert window.toolbar_buttons["themeButton"].text() == "Dark theme"
    harness.pump(lambda: ctx.jobs.idle)
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))["appearance"] == "light"
    about.accept()


# --------------------------------------------------------------------------
# Stale completions, readers and the pool
# --------------------------------------------------------------------------


def test_rapid_sort_by_a_then_b_shows_only_b(harness, tmp_path, monkeypatch):
    case = county_case()
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case)
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    harness.pump(shown(window, tab, 8))
    table = table_of(window, tab)
    real = table_module.build_index
    a_entered, a_release = threading.Event(), threading.Event()

    def held_build(view, *, sort=(), filters=(), cancel=None):
        if sort and sort[0].column == 0 and not a_release.is_set():
            a_entered.set()
            a_release.wait(BOUND)  # does not look at its token: finishes all the same
            return real(view, sort=sort, filters=filters)
        return real(view, sort=sort, filters=filters, cancel=cancel)

    monkeypatch.setattr(table_module, "build_index", held_build)
    job_a = table.sort(0)
    assert a_entered.wait(BOUND)
    assert table.model.busy_section == 0 and table.cancel_sort_button.isVisible()
    job_b = table.sort(4)
    assert job_a.cancelled  # superseded
    harness.pump(lambda: not table.sorting)
    assert table.model.sorted_by == (4, False)
    a_release.set()
    assert job_a.done.wait(BOUND)
    harness.pump(lambda: table.dropped >= 1)
    assert table.model.sorted_by == (4, False) and job_b.error is None  # A's late order was never shown
    harness.pump(lambda: tab.controller.readers() == 1)  # only the table's own reader remains


def test_close_during_a_queued_page_load(harness, tmp_path):
    case = large_case(2_000, n_measures=3, counties=4)
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case, "Large")
    # The page lane is held from before the run: no page of the table can load.
    hold, held = threading.Event(), threading.Event()
    ctx.jobs.execute("hold the page lane", lambda: (held.set(), hold.wait(BOUND)), lane=PAGES)
    try:
        assert held.wait(BOUND)
        run_checked(harness, window, tab)
        harness.pump(settled(tab))
        harness.pump(lambda: table_of(window, tab).model.view is not None)
        model = table_of(window, tab).model
        harness.pump(lambda: model.pending() > 0)  # a page is asked for, and waits
        assert model.cached_pages() == {}
        result = tab.controller.result
        window.close_tab(tab)
    finally:
        hold.set()
    harness.pump(lambda: result.closed)  # the reader the page held was let go of: nothing reads it
    assert model.cached_pages() == {}


def test_retry_started_and_the_tab_closed_before_the_run_is_handed_over(harness, tmp_path):
    case = county_case()
    case.on("data", Fatal(), where={"state": "44"})
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case)
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    old = tab.controller.result
    engine = ctx.engine
    engine.retry_gate.clear()
    page_of(window, tab).retry_button.click()
    assert engine.retry_entered.wait(BOUND)
    assert tab.running and "Starting…" in page_of(window, tab).progress.line.text()
    window.close_tab(tab)
    engine.retry_gate.set()
    harness.pump(lambda: engine.retry_runs and engine.retry_runs[0].state.terminal)
    run = engine.retry_runs[0]
    # Cancelled as soon as it was handed over; a run that is that quick may
    # finish first. Either way its result goes unshown and is closed.
    assert run.state in (RunState.CANCELLED, RunState.COMPLETED)
    harness.pump(lambda: run.result(timeout=0).closed)
    harness.pump(lambda: old.closed)
    assert tab.closed and tab.id not in window.views


def test_a_result_retired_while_the_table_reads_it(harness, tmp_path):
    case = county_case()
    ctx = harness.context(tmp_path, Scenario(case))
    disposals = []
    real_execute = ctx.jobs.execute

    def recording(name, fn, on_abandon=None, **kwargs):
        if name == "dispose":
            def body():
                disposals.append(threading.current_thread())
                fn()

            return real_execute(name, body, on_abandon, **kwargs)
        return real_execute(name, fn, on_abandon, **kwargs)

    ctx.jobs.execute = recording  # before any tab exists: each controller takes it as its executor
    window = harness.window(ctx)
    harness.pump(lambda: ctx.tabs.restored and ctx.tabs.tabs)
    tab = open_query(window, ctx, case)
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    harness.pump(shown(window, tab, 8))
    old = tab.controller.result
    tab.archive = None
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    harness.pump(lambda: table_of(window, tab).model.view is not None and tab.controller.result is not old)
    harness.pump(lambda: old.closed)  # retired while the table read it; closed once the table moved on
    assert disposals and threading.main_thread() not in disposals


# --------------------------------------------------------------------------
# A programming error in a slot
# --------------------------------------------------------------------------


def test_an_error_in_a_slot_is_logged_and_shown_and_the_window_goes_on(harness, tmp_path):
    import sys

    from cendat_gui.app import install_excepthook

    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    test_hook = sys.excepthook
    previous = install_excepthook(window)
    assert previous is test_hook
    try:
        button = window.toolbar_buttons["aboutButton"]
        button.clicked.disconnect()

        def broken():
            raise ZeroDivisionError("a slot that divides by zero")

        button.clicked.connect(broken)
        button.click()
        QApplication.processEvents()
    finally:
        sys.excepthook = test_hook
    assert window.app_notice.isVisible()
    assert "Something went wrong" in window.app_notice.text.text()
    assert str(ctx.log.path) in window.app_notice.text.text()
    assert "ZeroDivisionError" in ctx.log.path.read_text(encoding="utf-8")
    assert not harness.errors  # handled by the app's hook, not raised
    window.new_tab()  # the window still answers
    assert len(ctx.tabs.tabs) == 2


# --------------------------------------------------------------------------
# A cancelled key check keeps nothing; the field is masked
# --------------------------------------------------------------------------


class _HeldCheck:
    def __init__(self):
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self, credential):
        self.entered.set()
        assert self.release.wait(BOUND)
        return credential.same_as(Credential(TEST_KEY))


def _held_key_dialog(harness, tmp_path):
    check, backend = _HeldCheck(), MemoryKeychain()
    case = county_case()
    ctx = harness.context(tmp_path, Scenario(case), keyed=False, backend=backend, check=check)
    window = harness.window(ctx)
    harness.pump(lambda: ctx.tabs.restored and ctx.tabs.tabs)
    tab = open_query(window, ctx, case)
    run_checked(harness, window, tab)
    dialog = window.key_dialog
    dialog.field.setText(TEST_KEY)
    dialog.save_button.click()
    assert check.entered.wait(BOUND)
    return ctx, window, tab, dialog, check, backend


def test_the_key_field_is_masked_and_emptied_when_the_provider_takes_it(harness, tmp_path):
    ctx, window, tab, dialog, check, backend = _held_key_dialog(harness, tmp_path)
    assert dialog.field.echoMode() == QLineEdit.EchoMode.Password
    assert dialog.field.text() == ""  # emptied before the check has even answered
    check.release.set()
    harness.pump(lambda: not dialog.isVisible())


def test_cancelling_the_dialog_during_the_check_keeps_nothing(harness, tmp_path):
    ctx, window, tab, dialog, check, backend = _held_key_dialog(harness, tmp_path)
    notice_before = dialog.notice.text.text()
    dialog.cancel_button.click()
    assert not dialog.isVisible()
    check.release.set()
    harness.pump(lambda: dialog.future.done())
    assert dialog.future.result().kind == "cancelled"
    harness.pump(lambda: ctx.jobs.idle)
    assert backend.get_password("cendat-gui", ACCOUNT) is None
    assert ctx.keys.credential is None and ctx.keys.credentials() == ()
    assert "set_credential" not in ctx.engine.names() and not tab.running
    assert dialog.notice.text.text() == notice_before and not window.app_notice.isVisible()  # no late message


def test_closing_the_window_during_the_check_keeps_nothing(harness, tmp_path):
    ctx, window, tab, dialog, check, backend = _held_key_dialog(harness, tmp_path)
    window.close()
    assert not dialog.isVisible()
    check.release.set()
    harness.pump(lambda: window.finished, 30.0)
    harness.pump(lambda: dialog.future.done())
    assert dialog.future.result().kind == "cancelled"
    assert backend.get_password("cendat-gui", ACCOUNT) is None
    assert ctx.keys.credential is None and ctx.keys.credentials() == ()
    assert "set_credential" not in ctx.engine.names()


# --------------------------------------------------------------------------
# Replacing a tab's archive while the result loaded from it is on screen
# --------------------------------------------------------------------------


class _RecordingOps:
    """The store's operations, noting when a tab's archive is set aside; the
    final move of a new archive into place fails when ``fail`` is set."""

    def __init__(self, events, fail=False):
        from cendat_gui.store.atomic import Ops

        self.base = Ops()
        self.events = events
        self.fail = fail

    def __getattr__(self, name):
        return getattr(self.base, name)

    def rename(self, source, target):
        if target.name.startswith(".archive.old-"):
            self.events.append(("aside", threading.current_thread()))
        if self.fail and source.name.startswith(".archive.new-"):
            raise OSError(5, "Input/output error")
        self.base.rename(source, target)


def _restored_incomplete_tab(harness, tmp_path, ops):
    case = county_case()
    case.on("data", Fatal(), where={"state": "44"})
    scenario = Scenario(case)  # the refusal is used up by the first run
    ctx, window = harness.launch(tmp_path, scenario)
    tab = open_query(window, ctx, case)
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    harness.quit(window)
    ctx2 = harness.context(tmp_path, scenario, session_ops=ops)
    window2 = harness.window(ctx2)
    harness.pump(lambda: ctx2.tabs.restored and ctx2.tabs.tabs)
    (back,) = ctx2.tabs.tabs
    harness.pump(shown(window2, back, 3))  # the table shows the result loaded from the archive
    return ctx2, window2, back


def _archive_rows(path):
    from cendat.engine import load_result

    result = load_result(path)
    try:
        return result.view().n_rows
    finally:
        result.close()


def test_run_again_replaces_the_archive_after_the_old_result_is_closed(harness, tmp_path, monkeypatch):
    events = []
    ctx, window, tab = _restored_incomplete_tab(harness, tmp_path, _RecordingOps(events))
    old = tab.controller.result
    real_close = type(old).close

    def recording_close(self):
        if self is old:
            events.append(("close", threading.current_thread()))
        return real_close(self)

    monkeypatch.setattr(type(old), "close", recording_close)
    run_checked(harness, window, tab)
    harness.pump(lambda: not tab.running and not tab.controller.jobs() and ("aside", ) in [e[:1] for e in events])
    harness.pump(shown(window, tab, 8))
    closes = [e for e in events if e[0] == "close"]
    assert len(closes) == 1 and closes[0][1] is not threading.main_thread()
    assert [e[0] for e in events].index("close") < [e[0] for e in events].index("aside")
    archive = tmp_path / "session" / tab.id / "archive"
    assert _archive_rows(archive) == 8  # the new archive is on disk
    assert sorted(p.name for p in archive.parent.iterdir()) == ["archive"]


def test_a_failed_swap_keeps_the_old_archive_and_the_new_result_on_screen(harness, tmp_path):
    from cendat.engine import archive_info

    events = []
    ctx, window, tab = _restored_incomplete_tab(harness, tmp_path, _RecordingOps(events, fail=True))
    archive = tmp_path / "session" / tab.id / "archive"
    manifest = (archive / "manifest.json").read_bytes()
    run_checked(harness, window, tab)
    harness.pump(lambda: not tab.running and not tab.controller.jobs() and tab.message
                 and "could not be kept" in tab.message)
    harness.pump(shown(window, tab, 8))  # the new result, from memory
    assert (archive / "manifest.json").read_bytes() == manifest and _archive_rows(archive) == 3
    assert sorted(p.name for p in archive.parent.iterdir()) == ["archive"]  # nothing half-swapped beside it
    assert ctx.session_writer.flush(BOUND)
    document = json.loads((tmp_path / "session.json").read_text(encoding="utf-8"))
    assert document["tabs"][0]["archive"] == archive_info(archive).query.digest()


# --------------------------------------------------------------------------
# Text from outside is plain text
# --------------------------------------------------------------------------

MARKUP = '<b>bold</b><img src=x><a href="http://example.invalid">link</a>'


def _markup_case():
    import dataclasses

    from cendat.testing import TableUniverse

    case = county_case({"10": ["001", "003"]})
    columns = tuple(dataclasses.replace(c, label=MARKUP) if c.name == "B01001_001E" else c for c in case.columns[0])
    case.columns = (columns,)
    universe = case.universes[0]
    rows = [tuple(MARKUP if name == "NAME" else value for name, value in zip(universe.names, row))
            for row in universe.rows]
    case.universes = (TableUniverse(universe.names, rows),)
    return case


def test_text_from_outside_shows_literally_and_links_nothing(harness, tmp_path):
    from PySide6.QtCore import Qt

    case = _markup_case()
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case, MARKUP)
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    harness.pump(shown(window, tab, 2))
    ctx.tabs._say(tab, MARKUP, "warn")
    window.app_notice.say(MARKUP, "bad")
    model = table_of(window, tab).model
    column = [c.name for c in model.view.columns].index("B01001_001E")
    name_column = [c.name for c in model.view.columns].index("NAME")
    harness.pump(lambda: model.data(model.index(0, name_column)) == MARKUP)
    assert model.headerData(column, Qt.Orientation.Horizontal).startswith("<b>bold</b><img src=x>")  # literally
    tip = model.headerData(column, Qt.Orientation.Horizontal, Qt.ItemDataRole.ToolTipRole)
    assert tip.startswith("<qt>") and "&lt;img src=x&gt;" in tip and "<img" not in tip
    assert "&lt;a href=&quot;http://example.invalid&quot;&gt;" in tip  # the whole label, escaped
    index = window._index_of(tab)
    assert window.tabbar.tabText(index) == MARKUP and "&lt;b&gt;" in window.tabbar.tabToolTip(index)
    assert page_of(window, tab).message.text.text() == MARKUP and window.app_notice.text.text() == MARKUP
    for widget in QApplication.allWidgets():
        if isinstance(widget, QLabel):
            if widget.objectName() == "keyLink":
                continue
            assert widget.textFormat() == Qt.TextFormat.PlainText, widget.objectName()
            assert not widget.openExternalLinks(), widget.objectName()
            assert not widget.textInteractionFlags() & Qt.TextInteractionFlag.LinksAccessibleByMouse


def test_opening_a_path_that_is_not_a_local_query_file_says_so(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    not_query = tmp_path / "notes.txt"
    not_query.write_text("hello", encoding="utf-8")
    for path in (str(tmp_path / "missing.cendat.json"), str(not_query), str(tmp_path), "\\\\server\\share\\q.json"):
        window.app_notice.say(None)
        window.open_files([path])
        harness.pump(lambda: window.app_notice.isVisible())
        assert window.app_notice.text.text().startswith("Could not open"), path
    assert len(ctx.tabs.tabs) == 1 and not harness.errors


def test_opening_a_query_file_opens_a_tab_and_runs_nothing(harness, tmp_path):
    from cendat_gui.store.guard import NO_KEYS
    from cendat_gui.store.querydoc import save_query_file

    case = county_case()
    path = tmp_path / "counties.cendat.json"
    save_query_file(path, case.query, None, NO_KEYS)
    ctx, window = harness.launch(tmp_path / "data", Scenario(case))
    window.open_files([str(path)])
    harness.pump(lambda: len(ctx.tabs.tabs) == 2)
    opened = ctx.tabs.tabs[-1]
    assert opened.name == "counties" and opened.query.digest() == case.query.digest()
    assert not opened.running and "start" not in ctx.engine.names()


# --------------------------------------------------------------------------
# A failure only a key can fix offers the key, not a retry
# --------------------------------------------------------------------------


def test_a_refused_key_offers_enter_a_key_then_the_retry(harness, tmp_path):
    from cendat_gui.tabs import KEY_REFUSED, KEY_REPLACED

    case = county_case()
    case.on("data", Fatal(kind="invalid_key", status=200), where={"state": "44"})
    # The run starts with a key the service refuses; the one entered is another.
    ctx, window = harness.launch(tmp_path, Scenario(case), credential=Credential(OTHER_KEY))
    tab = open_query(window, ctx, case)
    page = page_of(window, tab)
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    assert tab.facts.retry == "after_new_key"
    assert page.message.text.text() == KEY_REFUSED and page.key_button.isVisible()
    assert not page.retry_button.isVisible()
    page.key_button.click()
    dialog = window.key_dialog
    dialog.field.setText(TEST_KEY)
    dialog.save_button.click()
    harness.pump(lambda: not dialog.isVisible() and page.retry_button.isVisible())
    assert page.message.text.text() == KEY_REPLACED and not page.key_button.isVisible()
    assert not tab.running  # a tab with a result retries by its button, not by itself
    tab.archive = None
    page.retry_button.click()
    harness.pump(settled(tab))
    harness.pump(shown(window, tab, 8))
    assert tab.badge == COMPLETE and not page.message.isVisible()


def test_no_key_at_all_offers_enter_a_key_and_then_runs(harness, tmp_path):
    from cendat_gui.tabs import KEY_NEEDED

    case = county_case()
    ctx, window = harness.launch(tmp_path, Scenario(case), keyed=False)
    tab = open_query(window, ctx, case)
    page = page_of(window, tab)
    click_run(harness, page)
    window.key_dialog.cancel_button.click()  # not now
    assert page.message.text.text() == KEY_NEEDED and page.key_button.isVisible()
    assert not page.retry_button.isVisible()
    page.key_button.click()
    dialog = window.key_dialog
    dialog.field.setText(TEST_KEY)
    dialog.save_button.click()
    harness.pump(settled(tab))
    harness.pump(shown(window, tab, 8))
    assert not page.key_button.isVisible() and tab.badge == COMPLETE


# --------------------------------------------------------------------------
# Work per wake-up is bounded
# --------------------------------------------------------------------------


def test_a_click_is_answered_within_two_wake_ups_of_a_backlog(harness, tmp_path):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    drains = []
    real_drain = ctx.jobs.drain

    def counting_drain(*args, **kwargs):
        drains.append(1)
        return real_drain(*args, **kwargs)

    ctx.jobs.drain = counting_drain
    delivered = []
    handles = [ctx.jobs.submit(f"backlog{k}", lambda token: None, delivered.append) for k in range(3000)]
    for h in handles:
        assert h.done.wait(BOUND)  # all of it waits; one wake-up is queued
    clicked_at = []
    button = window.toolbar_buttons["newTabTool"]
    button.clicked.connect(lambda: clicked_at.append(len(drains)))
    centre = QPointF(button.rect().center())
    for kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
        QApplication.postEvent(button, QMouseEvent(kind, centre, button.mapToGlobal(centre), Qt.MouseButton.LeftButton,
                                                   Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    harness.pump(lambda: clicked_at and len(delivered) == 3000, 30.0)
    assert clicked_at[0] <= 2  # the click's handler ran within two wake-ups of the backlog
    assert len(clicked_at) == 1 and len(drains) > 2  # the backlog took many bounded wake-ups, and emptied


def test_a_hidden_panel_is_refreshed_only_when_shown_and_then_once(harness, tmp_path):
    case = county_case()
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case)
    page = page_of(window, tab)
    log = page.panels["log"]
    before = log.refreshes
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    assert log.refreshes == before and log.dirty
    page.show_panel("log")
    assert log.refreshes == before + 1 and not log.dirty
    page.show_panel("table")
    page.show_panel("log")
    assert log.refreshes == before + 1  # nothing changed meanwhile: not drawn again


def test_a_press_and_release_straddling_a_refresh_make_one_action(harness, tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    case = county_case()
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = open_query(window, ctx, case)
    page = page_of(window, tab)
    harness.pump(lambda: page.run_button.isEnabled())  # once the check has come back
    QTest.mousePress(page.run_button, Qt.MouseButton.LeftButton)
    page.refresh()
    window.views[tab.id].refresh()
    QTest.mouseRelease(page.run_button, Qt.MouseButton.LeftButton)
    harness.pump(settled(tab))
    assert ctx.engine.names().count("start") == 1
    # The home screen's recent queries keep their buttons when a reload finds the same list.
    home_tab = ctx.tabs.open()
    home = window.views[home_tab.id].home
    harness.pump(lambda: len(home.recent_items) == 1)
    item = home.recent_items[0]
    QTest.mousePress(item, Qt.MouseButton.LeftButton)
    home.reload()
    harness.pump(lambda: ctx.jobs.idle)
    assert home.recent_items[0] is item
    QTest.mouseRelease(item, Qt.MouseButton.LeftButton)
    assert home_tab.screen == "page" and home_tab.query.digest() == case.query.digest()
