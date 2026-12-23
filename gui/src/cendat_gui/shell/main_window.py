"""The app's one window. Qt.

From the top: the tab strip (a state badge on each tab, close on each, a
new-tab button), the toolbar (the app's actions), a notice line for the
app's own news, the active tab (its home screen or its page), and the
footer (requests in flight; where the app is).

**Settings.** "Settings…" opens the settings dialog; the theme button is
its quick toggle for the appearance. Both change the settings through the
context; the window applies a change of appearance to the application
(every open window and dialog), and each window's theme button follows the
theme applied, whichever window or dialog changed it.

**Threads.** The window drains a tab only through its controller's drain
(:meth:`cendat_gui.tabs.Tabs.drain`), once per wake-up: one
:class:`~cendat_gui.wakeup.Wakeup` per tab, and one for the job runner. No
Qt signal carries an object from another thread. Nothing that can block
runs here: runs are started and retried on the pool (the controller does
it), results are loaded, saved and closed on the pool, and closing the app
closes the context on a thread of its own.

**Closing.** A running tab asks before it closes; then the run is
cancelled and the tab's folder is deleted once the run has ended, off this
thread. Closing the window with runs active asks once, naming the tabs;
then every run is cancelled, the window waits (a bounded time) for their
ends and for their results to be kept, closes the context on another
thread (the engine within its limit, the session written), and quits.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Optional

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QTabBar,
    QWidget,
)

from .. import APP_NAME, applog
from ..errors import describe
from ..jobs import Outcome
from ..openfiles import open_query
from ..tabs import BADGE_TEXT, PAGE, NeedKey
from ..theme.apply import STATE, apply_theme
from ..theme.tokens import METRICS
from ..wakeup import Wakeup
from .dialogs.about import AboutDialog
from .dialogs.key_dialog import KeyDialog
from .dialogs.settings_dialog import SettingsDialog
from .home import HomeScreen
from .tab_page import TabPage
from .widgets import Notice, box, button, label, plain_tip, repolish

#: How long quitting waits for cancelled runs to end and be kept.
QUIT_WAIT = 8.0
#: How often quitting looks whether the runs have ended.
QUIT_LOOK_MS = 50


class TabView(QStackedWidget):
    """One tab's screen: its home, or its page (made when first needed)."""

    def __init__(self, window: "MainWindow", tab: Any) -> None:
        super().__init__()
        self.window_ = window
        self.tab = tab
        self.setObjectName(f"tabView-{tab.id}")
        self.home: Optional[HomeScreen] = None
        self.page: Optional[TabPage] = None
        self.sync()

    def sync(self) -> None:
        tab, window = self.tab, self.window_
        if tab.screen == PAGE:
            if self.page is None:
                self.page = TabPage(window.ctx, tab, window.run_tab, window.ask_key_for)
                self.addWidget(self.page)
            self.setCurrentWidget(self.page)
        else:
            if self.home is None:
                self.home = HomeScreen(window.ctx, tab, lambda q, n: window.choose(tab, q, n), window.open_query_file)
                self.addWidget(self.home)
            self.setCurrentWidget(self.home)

    def refresh(self, update: Any = None) -> None:
        self.sync()
        if self.page is not None and self.currentWidget() is self.page:
            self.page.refresh(update)
        elif self.page is not None and update is not None:
            self.page.refresh(update)

    def dispose(self) -> None:
        if self.home is not None:
            self.home.dispose()
        if self.page is not None:
            self.page.dispose()


class MainWindow(QMainWindow):
    """``confirm(title, text) -> bool`` asks a yes-or-no question (a message
    box by default; tests answer it); ``choose_file() -> path or ''`` picks a
    query file; ``on_closed()`` is called once the context is closed."""

    def __init__(self, ctx: Any, *, confirm: Optional[Callable[[str, str], bool]] = None,
                 choose_file: Optional[Callable[[], str]] = None, on_closed: Optional[Callable[[], Any]] = None,
                 restore: bool = True) -> None:
        super().__init__()
        self.ctx = ctx
        self.confirm = confirm or self._ask
        self.choose_file = choose_file or self._file_dialog
        self.on_closed = on_closed
        self.views: dict = {}
        self.wakeups: dict = {}
        self.key_dialog: Optional[KeyDialog] = None
        self.about_dialog: Optional[AboutDialog] = None
        self.settings_dialog: Optional[SettingsDialog] = None
        self.quitting = False
        self.finished = False
        self._draining: Any = None
        self._switching = False
        self.setWindowTitle(APP_NAME)
        self.resize(METRICS["window_width"], METRICS["window_height"])
        self.setMinimumSize(METRICS["window_min_width"], METRICS["window_min_height"])

        self.jobs_wakeup = Wakeup(self._drain_jobs, self)
        ctx.jobs.set_wakeup(self.jobs_wakeup.request)
        self._quit_wakeup = Wakeup(self._finish_quit, self)

        central = QWidget()
        central.setObjectName("central")
        col = box("v", spacing=None, parent=central)
        col.addWidget(self._build_tabstrip())
        col.addWidget(self._build_toolbar())
        self.app_notice = Notice("appNotice")
        dismiss = self.app_notice.add_button(button("Dismiss", name="dismissNotice", role="plain"))
        dismiss.clicked.connect(lambda: self.app_notice.say(None))
        col.addWidget(self.app_notice)
        self.stack = QStackedWidget()
        self.stack.setObjectName("tabStack")
        col.addWidget(self.stack, 1)
        col.addWidget(self._build_footer())
        self.setCentralWidget(central)

        ctx.tabs.listen(self._on_tabs)
        self._stop_settings = ctx.listen_settings(self._settings_changed)
        problems = list(ctx.settings_problems)
        if ctx.library_problem:
            problems.append(ctx.library_problem)
        if problems:
            self.app_notice.say("\n".join(problems), "warn")
        if restore:
            ctx.tabs.restore()
        self.refresh_footer()

    # -- building ---------------------------------------------------------------------

    def _build_tabstrip(self) -> QWidget:
        strip = QWidget()
        strip.setObjectName("tabstrip")
        row = box("h", spacing="gap", parent=strip)
        row.setContentsMargins(METRICS["gap"], METRICS["gap"] // 2, METRICS["gap"], 0)
        self.tabbar = QTabBar()
        self.tabbar.setObjectName("tabBar")
        self.tabbar.setTabsClosable(True)
        self.tabbar.setMovable(False)
        self.tabbar.setExpanding(False)
        self.tabbar.setDrawBase(False)
        self.tabbar.setElideMode(self.tabbar.elideMode().ElideRight)
        self.tabbar.currentChanged.connect(self._tab_switched)
        self.tabbar.tabCloseRequested.connect(lambda i: self.close_tab(self._tab_at(i)))
        self.new_tab_button = button("+", name="newTab", role="plain", tip="New tab")
        self.new_tab_button.clicked.connect(self.new_tab)
        row.addWidget(self.tabbar)
        row.addWidget(self.new_tab_button)
        row.addStretch(1)
        return strip

    def _build_toolbar(self) -> QWidget:
        bar = QWidget()
        bar.setObjectName("toolbar")
        row = box("h", spacing="gap", parent=bar)
        row.setContentsMargins(METRICS["pad"], METRICS["gap"] - 2, METRICS["pad"], METRICS["gap"] - 2)
        row.addWidget(label(APP_NAME, name="appName"))
        self.toolbar_buttons = {
            "newTabTool": button("New tab", name="newTabTool"),
            "openQuery": button("Open query file…", name="openQuery"),
            "keyButton": button("Key…", name="keyButton", tip="Enter or replace the Census API key"),
            "settingsButton": button("Settings…", name="settingsButton",
                                     tip="The key, the limits on requests, the appearance, what opens at start, "
                                         "and how data is shown"),
            "themeButton": button("", name="themeButton", tip="Switch between the dark and light themes"),
            "aboutButton": button("About", name="aboutButton"),
        }
        b = self.toolbar_buttons
        b["newTabTool"].clicked.connect(self.new_tab)
        b["openQuery"].clicked.connect(self.open_query_file)
        b["keyButton"].clicked.connect(lambda: self.open_key_dialog())
        b["settingsButton"].clicked.connect(lambda: self.open_settings())
        b["themeButton"].clicked.connect(self.toggle_theme)
        b["aboutButton"].clicked.connect(self.open_about)
        row.addWidget(b["newTabTool"])
        row.addWidget(b["openQuery"])
        row.addStretch(1)
        row.addWidget(b["keyButton"])
        row.addWidget(b["settingsButton"])
        row.addWidget(b["themeButton"])
        row.addWidget(b["aboutButton"])
        self._theme_label()
        return bar

    def _build_footer(self) -> QWidget:
        footer = QWidget()
        footer.setObjectName("footer")
        row = box("h", spacing="pad", parent=footer)
        row.setContentsMargins(METRICS["pad"], METRICS["gap"] // 2, METRICS["pad"], METRICS["gap"] // 2)
        self.footer_requests = label("", name="footerRequests")
        self.footer_where = label("", name="footerWhere")
        row.addWidget(self.footer_requests, 1)
        if self.ctx.demo is not None:
            row.addWidget(label("Demo: sample data from the test kit; no network, no keychain", name="footerDemo"))
        row.addWidget(self.footer_where)
        return footer

    def buttons(self) -> list:
        """The window's own buttons (for the smoke report)."""
        return [self.new_tab_button, *self.toolbar_buttons.values()]

    # -- tabs ----------------------------------------------------------------------------

    def _tab_at(self, index: int) -> Any:
        tab_id = self.tabbar.tabData(index)
        return self.ctx.tabs.find(tab_id) if tab_id else None

    def _index_of(self, tab: Any) -> int:
        for i in range(self.tabbar.count()):
            if self.tabbar.tabData(i) == tab.id:
                return i
        return -1

    def _on_tabs(self, event: str, tab: Any) -> None:
        if event == "opened":
            self._add_tab(tab)
        elif event == "closed":
            self._remove_tab(tab)
        elif event == "activated" and tab is not None:
            self._show_tab(tab)
        elif event == "changed" and tab is not None:
            self._badge(tab)
            view = self.views.get(tab.id)
            if view is not None and self._draining is not tab:
                view.refresh()
            self.refresh_footer()
        elif event == "restored":
            if self.ctx.tabs.restore_problem:
                self.app_notice.say(self.ctx.tabs.restore_problem, "warn")
            if not self.ctx.tabs.tabs and not self.ctx.tabs.closed:
                self.ctx.tabs.open()
        elif event == "recents":
            for view in self.views.values():
                if view.home is not None:
                    view.home.reload()

    def _add_tab(self, tab: Any) -> None:
        view = TabView(self, tab)
        self.views[tab.id] = view
        self.stack.addWidget(view)
        wakeup = Wakeup(lambda t=tab: self._drain(t), self)
        self.wakeups[tab.id] = wakeup
        tab.attach_waker(wakeup.request)
        position = self.ctx.tabs.tabs.index(tab) if tab in self.ctx.tabs.tabs else self.tabbar.count()
        self._switching = True
        try:
            index = self.tabbar.insertTab(position, tab.name)
            self.tabbar.setTabData(index, tab.id)
            badge = label(BADGE_TEXT[tab.badge], name=f"badge-{tab.id}", badge=tab.badge)
            self.tabbar.setTabButton(index, QTabBar.ButtonPosition.LeftSide, badge)
        finally:
            self._switching = False
        self._badge(tab)

    def _remove_tab(self, tab: Any) -> None:
        wakeup = self.wakeups.pop(tab.id, None)
        if wakeup is not None:
            wakeup.close()
        view = self.views.pop(tab.id, None)
        index = self._index_of(tab)
        self._switching = True
        try:
            if index >= 0:
                self.tabbar.removeTab(index)
        finally:
            self._switching = False
        if view is not None:
            view.dispose()
            self.stack.removeWidget(view)
            view.deleteLater()
        self.refresh_footer()

    def _show_tab(self, tab: Any) -> None:
        view = self.views.get(tab.id)
        if view is None:
            return
        index = self._index_of(tab)
        self._switching = True
        try:
            self.tabbar.setCurrentIndex(index)
        finally:
            self._switching = False
        self.stack.setCurrentWidget(view)
        self.ctx.tabs.ensure_loaded(tab)
        view.refresh()
        self.refresh_footer()

    def _tab_switched(self, index: int) -> None:
        if self._switching or index < 0:
            return
        tab = self._tab_at(index)
        if tab is not None:
            self.ctx.tabs.activate(tab)

    def _badge(self, tab: Any) -> None:
        index = self._index_of(tab)
        if index < 0:
            return
        badge = self.tabbar.tabButton(index, QTabBar.ButtonPosition.LeftSide)
        if badge is not None:
            text = "Cancelling…" if tab.running and tab.cancelling else BADGE_TEXT[tab.badge]
            badge.setText(text)
            if badge.property("badge") != tab.badge:
                badge.setProperty("badge", tab.badge)
                repolish(badge)
            badge.ensurePolished()
            badge.setFixedSize(badge.sizeHint())
        # Setting the text lays the tab out again, with the badge's new size.
        self.tabbar.setTabText(index, tab.name)
        self.tabbar.setTabToolTip(index, plain_tip(f"{tab.name} · {BADGE_TEXT[tab.badge]}"))

    def new_tab(self) -> Any:
        return self.ctx.tabs.open()

    def choose(self, tab: Any, query: Any, name: Optional[str]) -> None:
        self.ctx.tabs.choose(tab, query, name)

    def close_tab(self, tab: Any) -> None:
        if tab is None or tab.closed:
            return
        if tab.running and not self.confirm(
                "Close tab", f"“{tab.name}” is running. Cancel its run and close the tab? Nothing of it is kept."):
            return
        self.ctx.tabs.close(tab)

    def run_tab(self, tab: Any) -> None:
        try:
            self.ctx.tabs.run(tab)
        except NeedKey:
            self.open_key_dialog(after=tab)
        view = self.views.get(tab.id)
        if view is not None:
            view.refresh()

    # -- drains ----------------------------------------------------------------------------

    def _drain(self, tab: Any) -> None:
        if tab.closed:
            return
        self._draining = tab
        try:
            update = self.ctx.tabs.drain(tab)
        finally:
            self._draining = None
        view = self.views.get(tab.id)
        if view is not None and update is not None:
            view.refresh(update)
        if self.ctx.tabs.active is tab:
            self.refresh_footer()

    def _drain_jobs(self) -> None:
        self.ctx.jobs.drain()

    # -- the footer -------------------------------------------------------------------------

    def refresh_footer(self) -> None:
        tabs = self.ctx.tabs
        running = tabs.running_tabs() if not tabs.closed else []
        active = tabs.active
        parts = []
        if active is not None and active.running and active.controller.progress is not None:
            p = active.controller.progress
            parts.append(f"This tab: {p.done:,} of {'about ' if p.estimated else ''}{p.total:,} requests")
        elif active is not None and active.running:
            parts.append("This tab: starting")
        if running:
            parts.append(f"{len(running)} tab{'s' if len(running) != 1 else ''} running")
        in_flight, limit = self.ctx.requests_in_flight()
        parts.append(f"{in_flight:,} of at most {limit:,} requests in flight, shared by all tabs")
        self.footer_requests.setText(" · ".join(parts))
        self.footer_where.setText(f"Data: {self.ctx.root}")

    # -- actions ----------------------------------------------------------------------------

    def open_key_dialog(self, after: Any = None, reason: Optional[str] = None,
                        parent: Optional[QWidget] = None) -> KeyDialog:
        """The key dialog (``parent``: the dialog it opens over, if not the
        window). Its last outcome is kept by the context when it closes:
        the settings show it."""
        if self.key_dialog is not None and self.key_dialog.isVisible():
            return self.key_dialog

        def ready() -> None:
            for view in self.views.values():
                view.refresh()  # a failure only a key could fix is fixable now
            if after is not None and not after.closed and not after.running:
                self.run_tab(after)

        dialog = KeyDialog(self.ctx, parent or self, on_ready=ready, reason=reason)
        self.key_dialog = dialog
        dialog.finished.connect(lambda _result, d=dialog: self.ctx.note_key_outcome(d.last_outcome))
        dialog.open()
        return dialog

    def open_settings(self) -> SettingsDialog:
        """The settings dialog; when it closes, the focus goes back to the
        button that opened it."""
        if self.settings_dialog is not None and self.settings_dialog.isVisible():
            return self.settings_dialog
        dialog = SettingsDialog(self.ctx, self, confirm=self.confirm,
                                open_key_dialog=lambda over: self.open_key_dialog(parent=over))
        self.settings_dialog = dialog
        opener = self.toolbar_buttons["settingsButton"]
        dialog.finished.connect(lambda _result: opener.setFocus(Qt.FocusReason.OtherFocusReason))
        dialog.open()
        return dialog

    def ask_key_for(self, tab: Any) -> KeyDialog:
        """The tab's "Enter a key…": a tab with a result retries afterwards
        (by its button); a tab without one runs once the key is in use."""
        return self.open_key_dialog(after=None if tab.has_result else tab)

    def open_about(self) -> AboutDialog:
        dialog = AboutDialog(self.ctx, self)
        self.about_dialog = dialog
        dialog.open()
        return dialog

    def _theme_label(self) -> None:
        self.toolbar_buttons["themeButton"].setText("Light theme" if STATE.name == "dark" else "Dark theme")

    def toggle_theme(self) -> str:
        name = "light" if STATE.name == "dark" else "dark"
        self.ctx.change_settings(replace(self.ctx.settings, appearance=name))
        if STATE.name != name:  # the setting said so already: the theme applied follows it
            apply_theme(QApplication.instance(), name)
        self._theme_label()
        return name

    def _settings_changed(self, before: Any, after: Any) -> None:
        # Applying a theme restyles every widget of the application and holds
        # this thread for about a tenth to a third of a second. That is
        # accepted as the one exception to the window's few-millisecond
        # budget: a change of theme is a single deliberate action (a click
        # here or on the toolbar's toggle), never typing or scrolling.
        if after.appearance != before.appearance:
            apply_theme(QApplication.instance(), after.appearance)
            self._theme_label()

    def event(self, event: Any) -> bool:  # noqa: D102 - Qt's
        if event.type() == QEvent.Type.ApplicationPaletteChange and hasattr(self, "toolbar_buttons"):
            # Posted once a theme has been applied (from any window or
            # dialog): the theme button shows the theme in use.
            self._theme_label()
        return super().event(event)

    def open_query_file(self) -> None:
        path = self.choose_file()
        if path:
            self.open_files([path])

    def open_files(self, paths: list) -> None:
        """Open each query file in a new tab (read as a job; nothing runs)."""
        for path in paths:
            def work(_token: Any, p: str = path) -> Any:
                return open_query(p)  # a local, regular file only; read as a file from someone else

            def done(outcome: Outcome, p: str = path) -> None:
                if outcome.error is not None:
                    self.app_notice.say(describe(outcome.error), "bad")
                    return
                document = outcome.value
                name = Path(p.replace("\\", "/")).name.removesuffix(".cendat.json").removesuffix(".json")
                tab = self.ctx.tabs.open(document.query, name)
                if document.recipe_problem:
                    self.ctx.tabs._say(tab, document.recipe_problem, "warn")

            self.ctx.jobs.submit("open query file", work, done)
        self.raise_()
        self.activateWindow()

    def report_unexpected(self, exc: BaseException, where: str = "") -> str:
        """A programming error in a slot: logged with its traceback; a short
        line shown; the window keeps running."""
        text = applog.log_unexpected(exc, self.ctx.log, where)
        self.app_notice.say(text, "bad")
        return text

    def _ask(self, title: str, text: str) -> bool:  # pragma: no cover - a real message box; tests answer instead
        box_ = QMessageBox(QMessageBox.Icon.Question, title, "", QMessageBox.StandardButton.Yes
                           | QMessageBox.StandardButton.No, self)
        box_.setTextFormat(Qt.TextFormat.PlainText)  # tab names come from outside
        box_.setText(text)
        return box_.exec() == QMessageBox.StandardButton.Yes

    def _file_dialog(self) -> str:  # pragma: no cover - a real file dialog
        path, _ = QFileDialog.getOpenFileName(self, "Open a query file", "", "Query files (*.cendat.json *.json)")
        return path

    # -- closing ------------------------------------------------------------------------------

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt's name
        if self.finished:
            event.accept()
            return
        event.ignore()
        if self.quitting:
            return
        running = self.ctx.tabs.running_tabs()
        if running:
            names = ", ".join(f"“{t.name}”" for t in running)
            many = len(running) != 1
            if not self.confirm(
                    "Quit", f"{len(running)} tab{'s are' if many else ' is'} running: {names}. Cancel "
                            f"{'them' if many else 'it'} and quit? What has arrived is kept, with Retry, for the next start."):
                return
        self.begin_quit()

    def begin_quit(self) -> None:
        """Cancel every run, wait (bounded) for their ends and for their
        results to be kept, then close the context off this thread."""
        if self.quitting:
            return
        self.quitting = True
        for dialog in (self.key_dialog, self.settings_dialog, self.about_dialog):
            if dialog is not None and dialog.isVisible():
                dialog.reject()  # the key dialog's check, if any, keeps nothing
        self.ctx.tabs.cancel_all()
        self.app_notice.say("Closing: stopping the runs and keeping what arrived…", "info")
        self.centralWidget().setEnabled(False)
        self._quit_deadline = time.monotonic() + QUIT_WAIT
        self._quit_timer = QTimer(self)
        self._quit_timer.setInterval(QUIT_LOOK_MS)
        self._quit_timer.timeout.connect(self._look_quit)
        self._quit_timer.start()
        self._look_quit()

    def _look_quit(self) -> None:
        if self.ctx.tabs.busy() and time.monotonic() < self._quit_deadline:
            return
        self._quit_timer.stop()
        # No drain runs from here on: the context is closed on another thread.
        for wakeup in self.wakeups.values():
            wakeup.close()
        self.jobs_wakeup.close()
        ctx, wake = self.ctx, self._quit_wakeup.request

        def shut() -> None:
            try:
                ctx.close()
            finally:
                wake()

        self.closer = threading.Thread(target=shut, name="cendat-close", daemon=True)
        self.closer.start()

    def _finish_quit(self) -> None:
        self.finished = True
        self._stop_settings()
        for view in self.views.values():
            view.dispose()
        self.close()
        if self.on_closed is not None:
            self.on_closed()
