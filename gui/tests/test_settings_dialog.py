"""The Settings dialog over the window, offscreen: each setting changed
through it is saved and in force where the dialog says; refusals and
failed saves are said; the key section shows a state in each case the
provider can be in, and never the key; Remove, restore defaults, the
keyboard, and closing with a job in flight. Every test fails on a Qt
warning, an exception in a slot, or a blocking engine or keychain call on
the window's thread (see windowkit)."""

import json
import threading
from dataclasses import replace

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QWidget,
)

from cendat.engine import Credential  # noqa: E402
from cendat.testing import TEST_KEY, Gate, Scenario, Stall, county_case  # noqa: E402

from cendat_gui import context as context_module  # noqa: E402
from cendat_gui.context import MemoryKeychain  # noqa: E402
from cendat_gui.keychain import ACCOUNT, SERVICE  # noqa: E402
from cendat_gui.store import StoreError  # noqa: E402
from cendat_gui.store.key import KEYCHAIN, NONE, SESSION  # noqa: E402
from cendat_gui.tabs import COMPLETE  # noqa: E402
from cendat_gui.theme.apply import STATE  # noqa: E402

from .windowkit import BOUND, click_run, run_checked, UnusableKeychain, harness, qapp  # noqa: E402, F401

#: A made-up key, well formed (40 letters and digits), stored in the fake
#: keychain: it must appear nowhere the dialog shows anything.
MADE_UP_KEY = "Mk3" * 13 + "Q"
OTHER_KEY = "Zx9" * 10 + "Q1"  # well formed; the fake check refuses it


def page_of(window, tab):
    return window.views[tab.id].page


def table_of(window, tab):
    return page_of(window, tab).panels["table"]


def settled(tab):
    return lambda: not tab.running and not tab.controller.jobs() and tab.archive is not None


def saved(root):
    return json.loads((root / "settings.json").read_text(encoding="utf-8"))


def open_dialog(harness, window):
    window.toolbar_buttons["settingsButton"].click()
    dialog = window.settings_dialog
    assert dialog is not None and dialog.isVisible()
    return dialog


def no_save_pending(ctx):
    return lambda: not ctx.saving_settings and ctx.jobs.idle


def texts_of(widget):
    texts = [widget.toolTip(), widget.windowTitle(), widget.accessibleName(), widget.accessibleDescription(),
             widget.whatsThis(), widget.statusTip()]
    if isinstance(widget, (QLabel, QLineEdit, QAbstractButton)):
        texts.append(widget.text())
    if isinstance(widget, QAbstractSpinBox):
        texts.append(widget.text())
    if isinstance(widget, QPlainTextEdit):
        texts.append(widget.toPlainText())
    return texts


def assert_no_key_anywhere(*keys):
    for widget in QApplication.allWidgets():
        for text in texts_of(widget):
            for key in keys:
                assert key not in text, widget.objectName()
                assert key[:12] not in text, widget.objectName()  # nor a part of it


# --------------------------------------------------------------------------
# Opening; the layout; the scans
# --------------------------------------------------------------------------


def test_the_toolbar_opens_it_with_its_sections_and_every_control_named(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    dialog = open_dialog(harness, window)
    assert window.open_settings() is dialog  # one at a time
    heads = [w.text() for w in dialog.findChildren(QLabel) if w.objectName().endswith("SectionHead")]
    assert heads == ["Census API key", "Requests", "Appearance", "At start", "Data"]
    for name in ("keySectionWhat", "requestsSectionWhat", "appearanceSectionWhat", "startSectionWhat",
                 "dataSectionWhat"):
        assert dialog.findChild(QLabel, name).text()  # each says what it does and when
    unnamed = []
    for w in dialog.findChildren(QWidget):
        if w.focusPolicy() == Qt.FocusPolicy.NoFocus or not w.isVisibleTo(dialog):
            continue
        if w.parent() is not None and isinstance(w.parent(), QAbstractSpinBox):
            continue  # the number box's own editor: the box carries the name
        text = w.text() if isinstance(w, QAbstractButton) else ""
        if not (w.accessibleName() or text):
            unnamed.append(f"{type(w).__name__} {w.objectName()}")
    assert not unnamed, unnamed
    for w in dialog.findChildren(QLabel):
        assert w.textFormat() == Qt.TextFormat.PlainText, w.objectName()
        assert not w.openExternalLinks()
        assert not w.textInteractionFlags() & Qt.TextInteractionFlag.LinksAccessibleByMouse
    for w in dialog.findChildren(QWidget):
        tip = w.toolTip()
        assert not tip or tip.startswith("<qt>"), w.objectName()  # tooltips go through plain_tip
    # Nothing it cannot do yet is offered.
    words = " ".join(w.text() for w in dialog.findChildren(QLabel)).lower()
    for absent in ("library", "location", "threshold", "clean", "map", "timeout"):
        assert absent not in words, absent
    dialog.accept()


def test_the_focus_goes_back_to_the_settings_button(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    other = window.toolbar_buttons["newTabTool"]
    other.setFocus()
    harness.pump(lambda: window.focusWidget() is other)
    dialog = open_dialog(harness, window)  # by a click: the focus was elsewhere
    dialog.reject()
    harness.pump(lambda: window.focusWidget() is window.toolbar_buttons["settingsButton"])


# --------------------------------------------------------------------------
# Each setting: saved, and in force where the dialog says
# --------------------------------------------------------------------------


def test_appearance_is_applied_at_once_to_every_open_window_and_saved(harness, tmp_path, qapp):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    ctx, window = harness.launch(tmp_path / "a", Scenario(county_case()))
    other_ctx, other = harness.launch(tmp_path / "b", Scenario(county_case()))
    assert STATE.name == "dark"
    dialog = open_dialog(harness, window)
    dialog.appearance_radios["light"].click()
    assert STATE.name == "light" and STATE.appearance == "light" and "#ffffff" in qapp.styleSheet()
    harness.pump(lambda: window.toolbar_buttons["themeButton"].text() == "Dark theme"
                 and other.toolbar_buttons["themeButton"].text() == "Dark theme")
    harness.pump(no_save_pending(ctx))
    assert saved(tmp_path / "a")["appearance"] == "light" and dialog.status.text() == "Saved."
    # The toolbar's quick toggle and the dialog show the same state.
    dialog.appearance_radios["system"].click()
    harness.pump(no_save_pending(ctx))
    assert saved(tmp_path / "a")["appearance"] == "system" and STATE.appearance == "system"
    dialog.accept()
    window.toggle_theme()
    expected = "light" if STATE.name == "light" else "dark"
    assert ctx.settings.appearance == expected
    again = open_dialog(harness, window)
    assert again.appearance_radios[expected].isChecked()
    again.accept()


def _labelled_case():
    import dataclasses

    case = county_case()
    case.columns = (tuple(dataclasses.replace(c, label="Estimate total population") if c.name == "B01001_001E" else c
                          for c in case.columns[0]),)
    return case


def test_headers_apply_to_an_open_table_through_its_header_model(harness, tmp_path):
    case = _labelled_case()
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = ctx.tabs.active
    window.choose(tab, case.query, "Counties")
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    table = table_of(window, tab)
    harness.pump(lambda: table.model.view is not None)
    model, view, shown = table.model, table.model.view, table._shown
    column = [c.name for c in view.columns].index("B01001_001E")
    label = view.columns[column].label
    assert label and label.split()[0] in model.headerData(column, Qt.Orientation.Horizontal)
    dialog = open_dialog(harness, window)
    dialog.header_radios["identifiers"].click()
    assert model.headerData(column, Qt.Orientation.Horizontal) == "B01001_001E"
    assert table.model is model and model.view is view and table._shown is shown and table.view_job is None
    assert table.table.model() is model
    harness.pump(no_save_pending(ctx))
    assert saved(tmp_path)["headers"] == "identifiers"
    dialog.header_radios["labels"].click()
    assert label.split()[0] in model.headerData(column, Qt.Orientation.Horizontal)
    # A table made afterwards starts with the setting in force.
    dialog.header_radios["identifiers"].click()
    dialog.accept()
    second = ctx.tabs.open(case.query, "Second")
    run_checked(harness, window, second)
    harness.pump(settled(second))
    harness.pump(lambda: table_of(window, second).model.view is not None)
    assert table_of(window, second).model.headerData(column, Qt.Orientation.Horizontal) == "B01001_001E"


def test_retries_are_used_by_the_next_run_and_not_the_running_one(harness, tmp_path):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = ctx.tabs.active
    window.choose(tab, case.query, "Counties")
    try:
        run_checked(harness, window, tab)
        assert gate.wait_entered(BOUND)
        dialog = open_dialog(harness, window)
        assert dialog.retries_spin.value() == 3
        dialog.retries_spin.setValue(6)
        assert ctx.run_settings.retries == 6
        assert ctx.engine.started_settings[-1].retries == 3  # the run going keeps its own
    finally:
        gate.release()
    harness.pump(settled(tab))
    harness.pump(no_save_pending(ctx))
    assert saved(tmp_path)["retries_per_request"] == 6
    dialog.accept()
    tab.archive = None
    run_checked(harness, window, tab)
    harness.pump(settled(tab))
    assert ctx.engine.started_settings[-1].retries == 6 and tab.badge == COMPLETE


def test_the_limit_is_saved_and_said_to_take_effect_at_the_next_start(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    in_use = ctx.limit_in_use()
    dialog = open_dialog(harness, window)
    assert "next started" in dialog.limit_note.text() and "until then" not in dialog.limit_note.text()
    dialog.limit_spin.setValue(7)
    harness.pump(no_save_pending(ctx))
    assert saved(tmp_path)["requests_in_flight"] == 7
    note = dialog.limit_note.text()
    assert "Takes effect when the app is next started" in note and f"at most {in_use:,} requests" in note
    window.refresh_footer()
    assert f"at most {in_use:,} requests in flight" in window.footer_requests.text()  # the limit in use
    dialog.limit_spin.setValue(in_use)
    harness.pump(no_save_pending(ctx))
    assert "until then" not in dialog.limit_note.text()
    dialog.accept()


def test_at_start_is_saved(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    dialog = open_dialog(harness, window)
    assert dialog.start_radios["session"].isChecked()
    dialog.start_radios["home"].click()
    harness.pump(no_save_pending(ctx))
    assert saved(tmp_path)["open_at_start"] == "home"
    dialog.accept()


def test_a_new_querys_default_and_an_existing_draft_unchanged(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    first = ctx.tabs.active
    window.choose(first, None, None)
    harness.pump(lambda: page_of(window, first) is not None)
    dialog = open_dialog(harness, window)
    dialog.attributes_check.click()
    harness.pump(no_save_pending(ctx))
    assert saved(tmp_path)["attributes"] is True
    dialog.accept()
    assert first.pane.draft.options.attributes is False
    second = window.new_tab()
    window.choose(second, None, None)
    harness.pump(lambda: page_of(window, second) is not None)
    pane = page_of(window, second).query_pane
    assert second.pane.draft.options.attributes is True and pane.attributes_check.isChecked()
    assert not page_of(window, first).query_pane.attributes_check.isChecked()


# --------------------------------------------------------------------------
# Refusals and failed saves
# --------------------------------------------------------------------------


def test_a_refused_value_is_put_back_with_its_reason_at_its_control(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    dialog = open_dialog(harness, window)
    saves = ctx.settings_saves
    assert dialog.change("retries_per_request", 99) is False  # as a control would ask, beyond the record's bound
    issue = dialog.issues["retries_per_request"]
    assert issue.isVisible() and "retries per request (0 to 10)" in issue.text() and "in use is kept" in issue.text()
    assert dialog.retries_spin.value() == 3 and ctx.settings.retries_per_request == 3 and ctx.settings_saves == saves
    dialog.retries_spin.setValue(2)  # a good value clears the reason
    assert not issue.isVisible() and ctx.settings.retries_per_request == 2
    assert dialog.change("appearance", "<b>purple</b>") is False
    assert "<b>" not in dialog.issues["appearance"].text() and dialog.appearance_radios["system"].isChecked()
    dialog.accept()


def test_a_failed_save_is_said_and_the_controls_show_what_is_in_force(harness, tmp_path, monkeypatch):
    def failing(path, settings, guard, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        raise StoreError("The settings file could not be written (the disk is full).", code="write")

    monkeypatch.setattr(context_module, "save_settings", failing)
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    dialog = open_dialog(harness, window)
    dialog.retries_spin.setValue(5)
    harness.pump(lambda: dialog.notice.isVisible())
    text = dialog.notice.text.text()
    assert "in use until the app closes" in text and "not saved" in text and "disk is full" in text
    assert dialog.retries_spin.value() == 5 == ctx.settings.retries_per_request == ctx.run_settings.retries
    assert ctx.settings_saved.retries_per_request == 3 and not (tmp_path / "settings.json").exists()
    assert dialog.status.text() == ""
    monkeypatch.setattr(context_module, "save_settings", _real_save())
    dialog.retries_spin.setValue(4)
    harness.pump(lambda: not dialog.notice.isVisible() and dialog.status.text() == "Saved.")
    assert saved(tmp_path)["retries_per_request"] == 4
    dialog.accept()


def _real_save():
    from cendat_gui.store.settings import save_settings

    return save_settings


# --------------------------------------------------------------------------
# The key section: a state in each case, never the key
# --------------------------------------------------------------------------


class GatedKeychain(MemoryKeychain):
    """A keychain held in memory whose calls wait at a gate (a keychain
    waiting on a prompt nobody answers), or are refused."""

    def __init__(self, refuse=False):
        super().__init__()
        self.gate = threading.Event()
        self.gate.set()
        self.refuse = refuse

    def _wait(self):
        assert self.gate.wait(BOUND)
        if self.refuse:
            raise PermissionError("access denied by the user")

    def get_password(self, service, username):
        self._wait()
        return super().get_password(service, username)

    def delete_password(self, service, username):
        self._wait()
        super().delete_password(service, username)


def _loaded(harness, tmp_path, backend, **kwargs):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()), keyed=False, backend=backend, **kwargs)
    ctx.load_key()
    harness.pump(lambda: ctx.key_outcome is not None)
    return ctx, window


def _key_texts(dialog):
    return dialog.key_where.text(), dialog.key_last.text()


def test_the_key_section_with_no_key(harness, tmp_path):
    ctx, window = _loaded(harness, tmp_path, MemoryKeychain())
    dialog = open_dialog(harness, window)
    where, last = _key_texts(dialog)
    assert ctx.keys.where == NONE and where.startswith("No key.") and "No key is stored" in last
    assert not dialog.remove_button.isEnabled() and dialog.replace_button.text() == "Enter a key…"
    dialog.accept()


def test_the_key_section_with_a_key_in_the_keychain_shows_no_part_of_it(harness, tmp_path):
    backend = MemoryKeychain()
    backend.set_password(SERVICE, ACCOUNT, MADE_UP_KEY)
    ctx, window = _loaded(harness, tmp_path, backend)
    harness.pump(lambda: ctx.engine.names().count("set_credential") == 1)
    dialog = open_dialog(harness, window)
    where, last = _key_texts(dialog)
    assert ctx.keys.where == KEYCHAIN and where.startswith("Stored in the system keychain")
    assert last == "A key is stored in the system keychain."
    assert dialog.remove_button.isEnabled() and dialog.replace_button.text() == "Replace…"
    assert_no_key_anywhere(MADE_UP_KEY)
    dialog.accept()


def test_the_key_section_with_a_key_for_this_session(harness, tmp_path):
    ctx, window = _loaded(harness, tmp_path, MemoryKeychain())
    future = ctx.keys.set_key(TEST_KEY, remember=False)
    ctx.jobs.watch("set", future, lambda outcome: ctx.note_key_outcome(outcome.value))
    harness.pump(lambda: ctx.keys.where == SESSION and ctx.key_outcome.kind == "session")
    dialog = open_dialog(harness, window)
    where, last = _key_texts(dialog)
    assert where.startswith("Held for this session only") and "not saved" in last
    assert dialog.remove_button.isEnabled()
    assert_no_key_anywhere(TEST_KEY)
    dialog.accept()


def test_the_key_section_after_a_refused_key_entered_from_it(harness, tmp_path):
    ctx, window = _loaded(harness, tmp_path, MemoryKeychain())
    dialog = open_dialog(harness, window)
    key_dialog = dialog.replace_key()
    assert key_dialog.isVisible() and key_dialog.parent() is dialog
    key_dialog.field.setText(OTHER_KEY)
    key_dialog.save_button.click()
    harness.pump(lambda: not key_dialog.busy)
    key_dialog.reject()
    harness.pump(lambda: "refused" in dialog.key_last.text())
    assert dialog.key_last.property("issue") is True and ctx.keys.where == NONE
    assert dialog.isVisible()
    assert_no_key_anywhere(OTHER_KEY)
    dialog.accept()


def test_the_key_section_when_there_is_no_keychain(harness, tmp_path):
    ctx, window = _loaded(harness, tmp_path, UnusableKeychain())
    dialog = open_dialog(harness, window)
    assert ctx.key_outcome.kind == "keychain_unavailable"
    assert "There is no system keychain" in dialog.key_last.text() and dialog.key_last.property("issue") is True
    dialog.accept()


def test_the_key_section_when_the_keychain_refuses_access(harness, tmp_path):
    ctx, window = _loaded(harness, tmp_path, GatedKeychain(refuse=True))
    dialog = open_dialog(harness, window)
    assert ctx.key_outcome.kind == "keychain_denied"
    assert "refused access" in dialog.key_last.text()
    assert "PermissionError" not in dialog.key_last.text()
    dialog.accept()


def test_the_key_section_when_the_keychain_times_out_then_is_busy(harness, tmp_path):
    backend = GatedKeychain()
    backend.gate.clear()
    try:
        ctx, window = _loaded(harness, tmp_path, backend, keychain_time_limit=0.2)
        dialog = open_dialog(harness, window)
        assert ctx.key_outcome.kind == "keychain_timeout"
        assert "did not answer" in dialog.key_last.text()
        dialog.accept()
        ctx.load_key()  # the first call is still unanswered
        harness.pump(lambda: ctx.key_outcome.kind == "keychain_busy")
        dialog = open_dialog(harness, window)
        assert "has not answered an earlier request" in dialog.key_last.text()
        dialog.accept()
    finally:
        backend.gate.set()


# --------------------------------------------------------------------------
# Remove
# --------------------------------------------------------------------------


def _stored(harness, tmp_path, backend=None, scenario=None):
    backend = backend or MemoryKeychain()
    backend.set_password(SERVICE, ACCOUNT, TEST_KEY)
    ctx, window = harness.launch(tmp_path, scenario or Scenario(county_case()), keyed=False, backend=backend)
    ctx.load_key()
    harness.pump(lambda: ctx.keys.where == KEYCHAIN and ctx.engine.names().count("set_credential") == 1)
    return ctx, window, backend


def test_remove_asks_once_and_a_no_keeps_the_key(harness, tmp_path):
    ctx, window, backend = _stored(harness, tmp_path)
    dialog = open_dialog(harness, window)
    harness.answer = False
    assert dialog.remove_key() is False
    assert len(harness.answers) == 1 and harness.answers[0][0] == "Remove the key"
    assert ctx.keys.where == KEYCHAIN and backend.get_password(SERVICE, ACCOUNT) == TEST_KEY
    dialog.accept()


def test_remove_with_confirmation_is_busy_then_says_the_key_is_gone(harness, tmp_path):
    backend = GatedKeychain()
    ctx, window, _ = _stored(harness, tmp_path, backend)
    dialog = open_dialog(harness, window)
    backend.gate.clear()
    try:
        dialog.remove_button.click()
        assert len(harness.answers) == 1
        assert dialog.key_busy and not dialog.remove_button.isEnabled() and not dialog.replace_button.isEnabled()
        assert dialog.remove_button.text() == "Removing…" and dialog.key_last.text() == "Removing the key…"
        dialog.retries_spin.setValue(1)  # the rest of the dialog stays usable meanwhile
        assert ctx.settings.retries_per_request == 1
    finally:
        backend.gate.set()
    harness.pump(lambda: not dialog.key_busy)
    assert ctx.keys.where == NONE and backend.get_password(SERVICE, ACCOUNT) is None
    assert dialog.key_last.text() == "The key was removed." and dialog.key_where.text().startswith("No key.")
    assert not dialog.remove_button.isEnabled() and not ctx.has_key()
    assert ctx.engine.names().count("set_credential") == 2  # the engine forgot it too
    assert_no_key_anywhere(TEST_KEY)
    dialog.accept()


def test_remove_while_a_run_is_active_says_the_run_keeps_its_key(harness, tmp_path):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    ctx, window, backend = _stored(harness, tmp_path, scenario=Scenario(case))
    tab = ctx.tabs.active
    window.choose(tab, case.query, "Counties")
    try:
        run_checked(harness, window, tab)
        assert gate.wait_entered(BOUND)
        dialog = open_dialog(harness, window)
        dialog.remove_button.click()
        title, text = harness.answers[-1]
        assert "1 tab is running: it keeps the key it started with" in text
        harness.pump(lambda: not dialog.key_busy and ctx.keys.where == NONE)
        assert tab.running
    finally:
        gate.release()
    harness.pump(settled(tab))
    assert tab.badge == COMPLETE  # the run finished with the key it started with
    dialog.accept()


def test_restore_defaults_asks_and_leaves_the_key(harness, tmp_path):
    ctx, window, backend = _stored(harness, tmp_path)
    dialog = open_dialog(harness, window)
    dialog.retries_spin.setValue(1)
    dialog.header_radios["identifiers"].click()
    dialog.attributes_check.click()
    harness.pump(no_save_pending(ctx))
    harness.answer = False
    assert dialog.restore_defaults() is False and ctx.settings.retries_per_request == 1
    harness.answer = True
    dialog.defaults_button.click()
    assert harness.answers[-1][0] == "Restore defaults" and "key is not touched" in harness.answers[-1][1]
    assert dialog.retries_spin.value() == 3 and dialog.header_radios["labels"].isChecked()
    assert not dialog.attributes_check.isChecked()
    harness.pump(no_save_pending(ctx))
    document = saved(tmp_path)
    assert (document["retries_per_request"], document["headers"], document["attributes"]) == (3, "labels", False)
    assert ctx.keys.where == KEYCHAIN and backend.get_password(SERVICE, ACCOUNT) == TEST_KEY
    dialog.accept()


# --------------------------------------------------------------------------
# The keyboard; closing with a job in flight
# --------------------------------------------------------------------------


def test_the_dialog_works_from_the_keyboard_alone(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    window.activateWindow()
    opener = window.toolbar_buttons["settingsButton"]
    opener.setFocus()
    harness.pump(lambda: QApplication.focusWidget() is opener)
    QTest.keyClick(opener, Qt.Key.Key_Space)
    harness.pump(lambda: window.settings_dialog is not None and window.settings_dialog.isVisible())
    dialog = window.settings_dialog
    dialog.activateWindow()
    dialog.replace_button.setFocus()
    harness.pump(lambda: QApplication.focusWidget() is dialog.replace_button)
    seen = []
    widget = dialog.replace_button
    for _ in range(40):
        QTest.keyClick(widget, Qt.Key.Key_Tab)
        harness.app.processEvents()
        widget = QApplication.focusWidget()
        seen.append(widget)
        if widget is dialog.done_button:
            break

    def reached(control):
        return control in seen or any(w is not None and w.parent() is control for w in seen)

    for control in (dialog.limit_spin, dialog.retries_spin, dialog.attributes_check, dialog.defaults_button,
                    dialog.done_button):
        assert reached(control), control.objectName()
    assert any(w in dialog.appearance_radios.values() for w in seen)
    assert any(w in dialog.header_radios.values() for w in seen)
    # Change by keys: a step up in the retries, Space on the check box, an arrow among the radios.
    dialog.retries_spin.setFocus()
    QTest.keyClick(dialog.retries_spin, Qt.Key.Key_Up)
    assert ctx.settings.retries_per_request == 4
    dialog.attributes_check.setFocus()
    QTest.keyClick(dialog.attributes_check, Qt.Key.Key_Space)
    assert ctx.settings.attributes is True
    radio = next(r for r in dialog.header_radios.values() if r.isChecked())
    radio.setFocus()
    QTest.keyClick(radio, Qt.Key.Key_Down)
    assert ctx.settings.headers == "identifiers"
    QTest.keyClick(dialog.retries_spin, Qt.Key.Key_Escape)
    harness.pump(lambda: not dialog.isVisible())
    # The window's focus is back on the button that opened the dialog (the
    # offscreen platform activates no window afterwards, so it is read from
    # the window rather than from the application).
    harness.pump(lambda: window.focusWidget() is opener)
    harness.pump(no_save_pending(ctx))
    document = saved(tmp_path)
    assert (document["retries_per_request"], document["attributes"], document["headers"]) == (4, True, "identifiers")


def test_closing_the_dialog_while_a_save_and_a_removal_are_in_flight(harness, tmp_path, monkeypatch):
    real = _real_save()
    gate = threading.Event()
    entered = threading.Event()

    def held(path, settings, guard, **kwargs):
        entered.set()
        assert gate.wait(BOUND)
        real(path, settings, guard, **kwargs)

    backend = GatedKeychain()
    ctx, window, _ = _stored(harness, tmp_path, backend)
    monkeypatch.setattr(context_module, "save_settings", held)
    dialog = open_dialog(harness, window)
    delivered = []
    dialog._saved = lambda outcome: delivered.append(("save", outcome))
    dialog._removed = lambda outcome: delivered.append(("remove", outcome))
    backend.gate.clear()
    try:
        dialog.retries_spin.setValue(2)
        assert entered.wait(BOUND)
        dialog.remove_button.click()
        dialog.reject()
        assert not dialog.isVisible() and dialog.owner.closed
    finally:
        gate.set()
        backend.gate.set()
    harness.pump(lambda: no_save_pending(ctx)() and ctx.keys.where == NONE and ctx.key_outcome.kind == "deleted")
    harness.pump(lambda: ctx.engine.names().count("set_credential") == 2)
    assert delivered == []  # nothing reached the closed dialog
    assert saved(tmp_path)["retries_per_request"] == 2  # and the work itself was done
    assert backend.get_password(SERVICE, ACCOUNT) is None
    ctx.change_settings(replace(ctx.settings, headers="identifiers"))
    harness.pump(no_save_pending(ctx))  # a closed dialog no longer listens


def test_quitting_closes_an_open_settings_dialog_and_keeps_its_last_change(harness, tmp_path):
    ctx, window = harness.launch(tmp_path, Scenario(county_case()))
    dialog = open_dialog(harness, window)
    dialog.retries_spin.setValue(9)
    dialog.header_radios["identifiers"].click()  # and quit at once: no save has been drained
    harness.quit(window)
    assert not dialog.isVisible() and dialog.owner.closed
    document = saved(tmp_path)
    assert (document["retries_per_request"], document["headers"]) == (9, "identifiers")


def test_the_key_never_appears_after_a_session_with_the_dialog(harness, tmp_path):
    backend = MemoryKeychain()
    backend.set_password(SERVICE, ACCOUNT, MADE_UP_KEY)
    ctx, window = _loaded(harness, tmp_path, backend)
    dialog = open_dialog(harness, window)
    dialog.retries_spin.setValue(2)
    dialog.header_radios["identifiers"].click()
    harness.pump(no_save_pending(ctx))
    assert_no_key_anywhere(MADE_UP_KEY)
    dialog.accept()
    assert Credential(MADE_UP_KEY).same_as(ctx.keys.credential)
    harness.quit(window)
    for path in (p for p in tmp_path.rglob("*") if p.is_file()):
        assert MADE_UP_KEY.encode() not in path.read_bytes(), path.name


def test_check_boxes_and_radio_buttons_have_a_visible_ring_in_both_themes(harness, qapp):
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QCheckBox, QRadioButton

    from cendat_gui.theme.apply import apply_theme
    from cendat_gui.theme.tokens import THEMES

    for name in ("dark", "light"):
        apply_theme(qapp, name)
        for kind in (QCheckBox, QRadioButton):
            widget = kind("x")
            widget.ensurePolished()
            ring = widget.palette().color(QPalette.ColorRole.Window)
            assert ring == QColor(THEMES[name]["ring"]), (name, kind.__name__)
            # The style draws the ring a little darker than this: it stands
            # apart from the surface the box sits on.
            surface = QColor(THEMES[name]["surface"])
            assert abs(ring.darker(140).lightness() - surface.lightness()) >= 60, name
            widget.deleteLater()
