"""One tab's page: the query pane on the left (the five fields, the request
plan and the actions), the results on the right. Qt.

The query pane is a panel made with the context and the tab
(:class:`~cendat_gui.workbench.query_pane.QueryPane`); the page calls its
``refresh`` after every drain of the tab, as it does the results' panels.

The results side is the progress line, the tab's message, the results
strip (one button per panel) and the panels. The panels come from
:func:`cendat_gui.results.panels`: adding one there adds it here. After
every drain of the tab the page refreshes its parts and calls each panel's
``refresh`` with the update.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtWidgets import QButtonGroup, QSplitter, QStackedWidget, QWidget

from ..results import panels
from ..tabs import KEY_NEEDED, KEY_REFUSED, KEY_REPLACED
from ..results.progress import ProgressView
from ..theme.tokens import METRICS
from ..workbench.query_pane import QueryPane
from .widgets import Notice, box, button, label


class TabPage(QWidget):
    def __init__(self, ctx: Any, tab: Any, run: Callable[[Any], Any], ask_key: Optional[Callable[[Any], Any]] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.tab = tab
        self._run = run
        self._ask_key = ask_key
        self._focused = False
        self.setObjectName("tabPage")
        outer = box("h", spacing=None, parent=self)
        self.splitter = QSplitter()
        self.splitter.setObjectName("pageSplitter")
        self.splitter.setChildrenCollapsible(False)
        outer.addWidget(self.splitter)

        # Left: the query and the actions.
        left = QWidget()
        left.setObjectName("queryPane")
        lcol = box("v", spacing=None, parent=left)
        head = QWidget()
        head.setObjectName("panelHead")
        hrow = box("h", parent=head)
        hrow.setContentsMargins(METRICS["pad"], METRICS["gap"], METRICS["pad"], METRICS["gap"])
        hrow.addWidget(label("Query", heading="3"))
        hrow.addStretch(1)
        self.stale = label("", name="staleNote", small=True, muted=True)
        hrow.addWidget(self.stale)
        lcol.addWidget(head)
        self.query_pane = QueryPane(ctx, tab, run=run, ask_key=ask_key)
        lcol.addWidget(self.query_pane, 1)
        # Run, Cancel and Retry are the pane's foot.
        self.run_button = self.query_pane.run_button
        self.cancel_button = self.query_pane.cancel_button
        self.retry_button = self.query_pane.retry_button
        left.setMinimumWidth(METRICS["query_pane"] - METRICS["pad_wide"] * 4)

        # Right: the results.
        right = QWidget()
        right.setObjectName("results")
        right.setMinimumWidth(METRICS["results_min"])
        rcol = box("v", spacing=None, parent=right)
        self.progress = ProgressView(tab)
        rcol.addWidget(self.progress)
        self.message = Notice("tabMessage")
        self.key_button = self.message.add_button(button("Enter a key…", name="enterKey"))
        self.key_button.clicked.connect(lambda: self._ask_key(self.tab) if self._ask_key else None)
        self.key_button.hide()
        rcol.addWidget(self.message)
        strip = QWidget()
        strip.setObjectName("resultsStrip")
        srow = box("h", spacing=None, parent=strip)
        srow.setContentsMargins(METRICS["gap"], 0, METRICS["gap"], 0)
        self.strip_group = QButtonGroup(self)
        self.strip_group.setExclusive(True)
        self.panel_stack = QStackedWidget()
        self.panels: dict = {}
        self.strip_buttons: dict = {}
        for k, cls in enumerate(panels()):
            panel = cls(ctx, tab)
            b = button(cls.title, name=f"strip-{cls.key}", role="strip")
            b.setCheckable(True)
            self.strip_group.addButton(b, k)
            b.clicked.connect(lambda _=False, key=cls.key: self.show_panel(key))
            srow.addWidget(b)
            self.panel_stack.addWidget(panel)
            self.panels[cls.key] = panel
            self.strip_buttons[cls.key] = b
        srow.addStretch(1)
        self.strip_meta = label("", name="stripMeta", small=True, muted=True)
        srow.addWidget(self.strip_meta)
        rcol.addWidget(strip)
        rcol.addWidget(self.panel_stack, 1)

        self.splitter.addWidget(left)
        self.splitter.addWidget(right)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        kept = tab.view.get("split") if isinstance(tab.view, dict) else None
        left_width = kept if isinstance(kept, int) and not isinstance(kept, bool) and \
            METRICS["query_pane"] // 2 <= kept <= METRICS["window_width"] * 2 else METRICS["query_pane"]
        self.splitter.setSizes([left_width, METRICS["window_width"] - left_width])
        # The divider is dragged; where it was left is kept in the tab's
        # view state, so the session brings it back.
        self.splitter.splitterMoved.connect(self._split_moved)
        first = next(iter(self.panels))
        self.show_panel(first)
        self.refresh()

    def _split_moved(self, position: int, _index: int) -> None:
        if self.tab.closed or self.tab.view.get("split") == position:
            return
        self.tab.view["split"] = position
        self.ctx.tabs.write_session()

    def show_panel(self, key: str) -> None:
        panel = self.panels[key]
        self.strip_buttons[key].setChecked(True)
        self.panel_stack.setCurrentWidget(panel)
        if panel.dirty:
            panel.dirty = False
            panel.refreshes += 1
            panel.refresh(None)
        panel.shown()

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt's name
        super().showEvent(event)
        if not self._focused and self.tab.pane is not None and self.tab.pane.draft.empty \
                and self.tab.pane.fixed is None:
            self._focused = True
            self.query_pane.focus_first()  # a new query: the focus in Product

    def refresh(self, update: Any = None) -> None:
        tab = self.tab
        self.query_pane.refresh(update)
        self.stale.setText("Results are from an earlier version of the query" if tab.stale and tab.has_result else "")
        self.progress.refresh()
        if tab.needs_key:
            # Only a key can fix this: the notice says so and offers the fix;
            # Retry is not offered (can_retry is false until a key is entered).
            text = KEY_REFUSED if tab.has_result and tab.facts is not None and not tab.facts.complete else KEY_NEEDED
            self.message.say(text, "bad")
            self.key_button.show()
        elif tab.key_replaced_since:
            self.message.say(KEY_REPLACED, "info")
            self.key_button.hide()
        else:
            self.message.say(tab.message, tab.message_kind)
            self.key_button.hide()
        facts = tab.facts
        self.strip_meta.setText("" if facts is None else f"{facts.rows:,} rows")
        current = self.panel_stack.currentWidget()
        for panel in self.panels.values():
            if panel is current and self.isVisible():
                panel.dirty = False
                panel.refreshes += 1
                panel.refresh(update)
            else:
                panel.note(update)  # refreshed once, when shown

    def dispose(self) -> None:
        self.query_pane.dispose()
        for panel in self.panels.values():
            panel.dispose()
