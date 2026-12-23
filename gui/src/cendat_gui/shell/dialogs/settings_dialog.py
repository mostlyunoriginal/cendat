"""The Settings dialog. Qt.

Opened from the toolbar. It holds only the settings whose effect exists in
the app, in five sections, each with a short head and a line saying what
it does and when it takes effect:

* **Census API key**: where the key is (none, the system keychain, this
  session only) and the key provider's last outcome, in its own words.
  Never the key or any part of it. "Replace…" opens the key dialog;
  "Remove" asks once, then removes the key through the provider.
* **Requests**: the limit on requests in flight, shared by all tabs (used
  from the next start: the engine in use keeps its own, and the dialog says
  so while the two differ), and the automatic retries (used by runs
  started afterwards).
* **Appearance**: dark, light or the system's, applied at once.
* **At start**: the tabs that were open always come back; in front is the
  one that was, or a new tab.
* **Data**: table headers with labels or identifiers only (applied at once
  to open tables), and whether a new query begins with margins of error
  and annotations.

A change is applied and saved as it is made; there is no OK or Cancel for
the whole dialog. What a change does is the context's
(:meth:`cendat_gui.context.Context.change_settings`): the dialog only shows
the settings in force and asks for changes. A value the settings record
refuses is put back, with the reason at its control. Saves and the key's
removal are jobs; their outcomes reach the dialog only while it is open
(its :class:`~cendat_gui.jobs.Owner` closes with it), and it stays usable
meanwhile. A save that fails is said, and every control shows the setting
in force.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QFrame,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QWidget,
)

from ...context import REQUESTS_IN_FLIGHT_BOUNDS, RETRIES_BOUNDS, with_setting
from ...jobs import Outcome, Owner
from ...store.key import KEYCHAIN, SESSION
from ...theme.tokens import METRICS
from ..widgets import Notice, box, button, label, repolish

APPEARANCE_CHOICES = (("dark", "Dark"), ("light", "Light"), ("system", "Follow the system"))
START_CHOICES = (("session", "The tab that was in front"),
                 ("home", "A new tab, with the others behind it"))
HEADER_CHOICES = (("labels", "Labels with identifiers"), ("identifiers", "Identifiers only"))


def _first_upper(text: str) -> str:
    return text[:1].upper() + text[1:]


class SettingsDialog(QDialog):
    """``confirm(title, text) -> bool`` asks a yes-or-no question (the
    window's); ``open_key_dialog(parent)`` opens the key dialog over this
    one and returns it."""

    def __init__(self, ctx: Any, parent: Optional[QWidget] = None, *, confirm: Callable[[str, str], bool],
                 open_key_dialog: Callable[[QWidget], Any]) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.confirm = confirm
        self._open_key_dialog = open_key_dialog
        self.owner = Owner("settings dialog")
        self.key_busy = False
        self.key_dialog: Any = None
        self.issues: dict = {}
        self.setObjectName("settingsDialog")
        self.setWindowTitle("Settings")
        self.setModal(True)
        self.setMinimumWidth(METRICS["dialog_width"] + METRICS["field_label"] * 2)

        col = box("v", margin="pad_wide", spacing="pad", parent=self)
        col.addWidget(label("Settings", heading="2", name="settingsTitle"))
        col.addWidget(label("Each change is used and saved as you make it.", muted=True, small=True,
                            name="settingsIntro"))
        scroll = QScrollArea()
        scroll.setObjectName("settingsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # the controls inside take the focus, not the frame
        inner = QWidget()
        inner.setObjectName("settingsInner")
        self.body = box("v", spacing="pad_wide", parent=inner)
        self._build_key()
        self._build_requests()
        self._build_appearance()
        self._build_start()
        self._build_data()
        self.body.addStretch(1)
        scroll.setWidget(inner)
        col.addWidget(scroll, 1)

        self.notice = Notice("settingsNotice")
        col.addWidget(self.notice)
        actions = box("h", spacing="gap")
        self.status = label("", name="settingsStatus", small=True, muted=True)
        actions.addWidget(self.status, 1)
        self.defaults_button = button("Restore defaults…", name="restoreDefaults",
                                      tip="Put the settings shown here back as they were when the app was "
                                          "installed; the key is not touched")
        self.defaults_button.clicked.connect(self.restore_defaults)
        self.done_button = button("Done", name="settingsDone", role="primary")
        self.done_button.clicked.connect(self.accept)
        actions.addWidget(self.defaults_button)
        actions.addWidget(self.done_button)
        col.addLayout(actions)
        for widget in self.findChildren(QAbstractButton):
            if hasattr(widget, "setAutoDefault"):
                widget.setAutoDefault(False)  # Return in a number box only enters the number

        # As tall as the smallest window allows; the sections scroll inside.
        self.resize(self.minimumWidth(), METRICS["window_min_height"])
        self._stop_listening = ctx.listen_settings(lambda _before, _after: self.sync())
        self.sync()
        self.show_key()

    # -- building --------------------------------------------------------------------

    def _section(self, title: str, what: str, name: str) -> Any:
        section = QWidget()
        section.setObjectName(name)
        col = box("v", spacing="gap", parent=section)
        col.addWidget(label(title, heading="3", name=f"{name}Head"))
        col.addWidget(label(what, wrap=True, muted=True, small=True, name=f"{name}What"))
        self.body.addWidget(section)
        return col

    def _row(self, col: Any, caption: str, *widgets: QWidget) -> Any:
        row = box("h", spacing="gap")
        name = label(caption, muted=True, small=True)
        name.setMinimumWidth(METRICS["field_label"] + METRICS["pad_wide"] * 2)
        name.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        row.addWidget(name)
        inner = box("v", spacing="gap")
        for widget in widgets:
            inner.addWidget(widget)
        row.addLayout(inner, 1)
        col.addLayout(row)
        return inner

    def _issue_label(self, key: str) -> Any:
        issue = label("", wrap=True, name=f"{key}Issue", issue=True)
        issue.hide()
        self.issues[key] = issue
        return issue

    def _radios(self, name: str, choices: tuple, caption: str) -> tuple:
        holder = QWidget()
        holder.setObjectName(f"{name}Choices")
        col = box("v", spacing="gap", parent=holder)
        group = QButtonGroup(self)
        group.setExclusive(True)
        radios = {}
        for value, text in choices:
            radio = QRadioButton(text)
            radio.setObjectName(f"{name}-{value}")
            radio.setAccessibleName(f"{caption}: {text}")
            group.addButton(radio)
            col.addWidget(radio)
            radio.toggled.connect(lambda on, v=value: on and self.change(name, v))
            radios[value] = radio
        return holder, radios

    def _spin(self, name: str, bounds: tuple, accessible: str) -> QSpinBox:
        spin = QSpinBox()
        spin.setObjectName(name)
        spin.setRange(*bounds)
        spin.setKeyboardTracking(False)  # a number is taken when it is entered, not at each digit
        spin.setAccessibleName(accessible)
        spin.setMinimumWidth(METRICS["column_width"] // 2 + METRICS["pad_wide"])
        return spin

    def _build_key(self) -> None:
        col = self._section("Census API key",
                            "Data requests need a key; browsing works without one. Replacing or removing the key "
                            "takes effect for runs started afterwards: a run already going keeps the key it "
                            "started with.", "keySection")
        self.key_where = label("", wrap=True, name="keyWhere")
        self.key_last = label("", wrap=True, small=True, name="keyLast")
        self._row(col, "Key", self.key_where)
        self._row(col, "Last outcome", self.key_last)
        buttons = QWidget()
        row = box("h", spacing="gap", parent=buttons)
        self.replace_button = button("Replace…", name="keyReplace")
        self.replace_button.clicked.connect(self.replace_key)
        self.remove_button = button("Remove", name="keyRemove", role="link")
        self.remove_button.clicked.connect(self.remove_key)
        row.addWidget(self.replace_button)
        row.addWidget(self.remove_button)
        row.addStretch(1)
        self.key_notice = Notice("settingsKeyNotice")
        self._row(col, "", buttons, self.key_notice)

    def _build_requests(self) -> None:
        col = self._section("Requests",
                            "One limit on requests in flight is shared by all tabs, so several running queries "
                            "do not multiply the load on the Census API.", "requestsSection")
        low, high = REQUESTS_IN_FLIGHT_BOUNDS
        self.limit_spin = self._spin("requestsInFlight", REQUESTS_IN_FLIGHT_BOUNDS,
                                     "At most this many requests in flight, shared by all tabs")
        self.limit_spin.valueChanged.connect(lambda value: self.change("requests_in_flight", value))
        self.limit_note = label("", wrap=True, small=True, muted=True, name="limitNote")
        self._row(col, "Requests in flight", self._with_words(self.limit_spin, f"at most ({low} to {high}), shared "
                                                                                  "by all tabs"),
                  self.limit_note, self._issue_label("requests_in_flight"))
        low, high = RETRIES_BOUNDS
        self.retries_spin = self._spin("retriesPerRequest", RETRIES_BOUNDS, "Automatic retries of a failed request")
        self.retries_spin.valueChanged.connect(lambda value: self.change("retries_per_request", value))
        self._row(col, "Automatic retries",
                  self._with_words(self.retries_spin, f"times ({low} to {high})"),
                  label("Each failed request is tried again this many times. Used by runs started from now on; "
                        "a run already going keeps its own.", wrap=True, small=True, muted=True, name="retriesNote"),
                  self._issue_label("retries_per_request"))

    @staticmethod
    def _with_words(control: QWidget, words: str) -> QWidget:
        holder = QWidget()
        row = box("h", spacing="gap", parent=holder)
        row.addWidget(control)
        row.addWidget(label(words, small=True, muted=True))
        row.addStretch(1)
        return holder

    def _build_appearance(self) -> None:
        col = self._section("Appearance", "Applied at once to every open window.", "appearanceSection")
        holder, self.appearance_radios = self._radios("appearance", APPEARANCE_CHOICES, "Appearance")
        self._row(col, "Theme", holder, self._issue_label("appearance"))

    def _build_start(self) -> None:
        col = self._section("At start",
                            "Used when the app is next started. The tabs that were open always come back, with "
                            "their results; this chooses which tab is in front.", "startSection")
        holder, self.start_radios = self._radios("open_at_start", START_CHOICES, "At start")
        self._row(col, "In front", holder, self._issue_label("open_at_start"))

    def _build_data(self) -> None:
        col = self._section("Data",
                            "Headers are applied at once to the tables open now. The option below is where a new "
                            "query begins; queries already begun keep their own.", "dataSection")
        holder, self.header_radios = self._radios("headers", HEADER_CHOICES, "Table headers")
        self._row(col, "Table headers", holder, self._issue_label("headers"))
        self.attributes_check = QCheckBox("Include margins of error and annotations")
        self.attributes_check.setObjectName("defaultAttributes")
        self.attributes_check.setAccessibleName("New queries include margins of error and annotations")
        self.attributes_check.toggled.connect(lambda on: self.change("attributes", bool(on)))
        self._row(col, "New queries", self.attributes_check, self._issue_label("attributes"))

    # -- showing what is in force ---------------------------------------------------

    def _controls(self) -> list:
        return [self.limit_spin, self.retries_spin, self.attributes_check, *self.appearance_radios.values(),
                *self.start_radios.values(), *self.header_radios.values()]

    def sync(self) -> None:
        """Every control shows the setting in force (signals held, so that
        showing a value never changes one)."""
        s = self.ctx.settings
        controls = self._controls()
        for control in controls:
            control.blockSignals(True)
        try:
            self.limit_spin.setValue(s.requests_in_flight)
            self.retries_spin.setValue(s.retries_per_request)
            self.attributes_check.setChecked(s.attributes)
            for radios, value in ((self.appearance_radios, s.appearance), (self.start_radios, s.open_at_start),
                                  (self.header_radios, s.headers)):
                for key, radio in radios.items():
                    radio.setChecked(key == value)
        finally:
            for control in controls:
                control.blockSignals(False)
        in_use = self.ctx.limit_in_use()
        if self.ctx.limit_waits_for_restart():
            self.limit_note.setText(f"Saved. Takes effect when the app is next started; until then at most "
                                    f"{in_use:,} requests are in flight (the limit in use, shown at the foot of the "
                                    "window).")
        else:
            self.limit_note.setText("A change takes effect when the app is next started.")

    def show_key(self) -> None:
        """Where the key is and the provider's last outcome: states, never
        the key."""
        where = self.ctx.keys.where
        if where == KEYCHAIN:
            text = "Stored in the system keychain. It is never shown, logged or written into scripts."
        elif where == SESSION:
            text = "Held for this session only: it is forgotten when the app closes."
        elif self.ctx.engine_keyed:
            text = "No key is stored. This copy of the app was started with a key of its own."
        else:
            text = "No key. Browsing works without one; the first run asks for it."
        self.key_where.setText(text)
        outcome = self.ctx.key_outcome
        if self.key_busy:
            self.key_last.setText("Removing the key…")
        else:
            self.key_last.setText(outcome.message if outcome is not None else "Nothing has been asked of the key "
                                                                                 "provider yet.")
        bad = outcome is not None and not outcome.ok and not self.key_busy
        if bool(self.key_last.property("issue")) != bad:
            self.key_last.setProperty("issue", bad)
            repolish(self.key_last)
        self.replace_button.setText("Replace…" if where in (KEYCHAIN, SESSION) else "Enter a key…")
        self.replace_button.setEnabled(not self.key_busy)
        self.remove_button.setEnabled(not self.key_busy and where in (KEYCHAIN, SESSION))
        self.remove_button.setText("Removing…" if self.key_busy else "Remove")

    def _say_issue(self, name: str, text: Optional[str]) -> None:
        issue = self.issues.get(name)
        if issue is None:
            return
        issue.setText(text or "")
        issue.setVisible(bool(text))

    # -- changes ------------------------------------------------------------------------

    def change(self, name: str, value: Any) -> bool:
        """Ask for one setting to change: in force and saving at once, or,
        when the settings record refuses the value, put back with the
        reason at its control. Whether it changed."""
        try:
            settings = with_setting(self.ctx.settings, name, value)
        except ValueError as exc:
            self._say_issue(name, f"{_first_upper(str(exc)).rstrip('.')}; the setting in use is kept.")
            self.sync()
            return False
        self._say_issue(name, None)
        if settings == self.ctx.settings:
            return False
        self.status.setText("Saving…")
        self.ctx.change_settings(settings, self._saved, owner=self.owner)
        return True

    def restore_defaults(self) -> bool:
        if not self.confirm("Restore defaults", "Put the settings shown here back at their defaults? The key is not "
                                                "touched."):
            return False
        for name in list(self.issues):
            self._say_issue(name, None)
        self.status.setText("Saving…")
        self.ctx.restore_default_settings(self._saved, owner=self.owner)
        return True

    def _saved(self, outcome: Outcome) -> None:
        if self.ctx.saving_settings:
            return  # a newer state is being saved: its outcome is the one to say
        if outcome.ok:
            self.status.setText("Saved.")
            self.notice.say(None)
        else:
            self.status.setText("")
            problem = self.ctx.settings_problem or "The settings could not be saved."
            self.notice.say(f"The change is in use until the app closes, but it was not saved: {problem}", "bad")
        self.sync()

    # -- the key ----------------------------------------------------------------------

    def replace_key(self) -> Any:
        dialog = self._open_key_dialog(self)
        self.key_dialog = dialog
        dialog.finished.connect(lambda _result: self.show_key())
        return dialog

    def remove_key(self) -> bool:
        if self.key_busy or self.ctx.keys.where not in (KEYCHAIN, SESSION):
            return False
        running = self.ctx.tabs.running_tabs()
        text = "Remove the key? Runs started afterwards have none until a key is entered again."
        if self.ctx.keys.where == KEYCHAIN:
            text = "Remove the key from the system keychain? Runs started afterwards have none until a key is " \
                   "entered again."
        if running:
            many = len(running) != 1
            text += (f" {len(running)} tab{'s are' if many else ' is'} running: "
                     f"{'they keep' if many else 'it keeps'} the key {'they' if many else 'it'} started with.")
        if not self.confirm("Remove the key", text):
            return False
        self.key_busy = True
        self.key_notice.say(None)
        self.show_key()
        self.ctx.remove_key(self._removed, owner=self.owner)
        return True

    def _removed(self, outcome: Outcome) -> None:
        self.key_busy = False
        if outcome.error is not None or outcome.value is None:
            self.key_notice.say("The key could not be removed. Try again.", "bad")
        elif not outcome.value.ok:
            self.key_notice.say(outcome.value.message, "warn")
        self.show_key()

    # -- closing ------------------------------------------------------------------------

    def done(self, result: int) -> None:  # noqa: N802 - Qt's name
        self.owner.close()
        self._stop_listening()
        super().done(result)
