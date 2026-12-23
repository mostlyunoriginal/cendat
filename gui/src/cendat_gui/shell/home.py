"""A new tab's home screen. Qt.

"New query" (an empty query pane, the focus in its first field), "Guided"
(present, not yet available) and "Workbench" (the same empty pane); under
them the recent queries and the saved queries (read from the store as jobs; an
empty list says so); "Open a query file…"; and the sample queries the
context offers. Choosing any of them opens the tab's page with that query.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QScrollArea, QWidget

from ..errors import describe
from ..jobs import Outcome, Owner
from ..store.recents import load_recents
from ..theme.tokens import METRICS
from ..querytext import describe_query
from .widgets import box, button, label, plain_tip

GUIDED = ("Guided", "Step by step: product and vintages, places, measures, then a review.", "Coming in a later version")
WORKBENCH = ("Workbench", "Everything on one screen: the query, what a run would send, and the results.", None)


class ModeCard(QPushButton):
    """A large button holding a title, a line of text and, for a mode that is
    not available yet, a note saying so."""

    def __init__(self, name: str, title: str, text: str, note: Optional[str] = None) -> None:
        super().__init__()
        self.setObjectName(name)
        self.setProperty("role", "mode")
        col = box("v", margin="pad_wide", spacing="gap", parent=self)
        parts = [label(title, heading="2", name=f"{name}Title"), label(text, wrap=True, muted=True)]
        if note:
            parts.append(label(note, small=True, name=f"{name}Note", badge="idle"))
        for part in parts:
            part.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            col.addWidget(part)
        col.addStretch(1)
        self.title = title

    def sizeHint(self) -> Any:  # noqa: N802 - Qt's name
        return self.layout().sizeHint()

    def minimumSizeHint(self) -> Any:  # noqa: N802 - Qt's name
        return self.layout().minimumSize()


def _card(title: str, name: str) -> tuple:
    card = QFrame()
    card.setObjectName(name)
    card.setProperty("card", True)
    col = box("v", spacing=None, parent=card)
    head = QWidget()
    head.setObjectName("cardHead")
    row = box("h", parent=head)
    row.setContentsMargins(METRICS["pad"], METRICS["gap"], METRICS["pad"], METRICS["gap"])
    row.addWidget(label(title, heading="3"))
    col.addWidget(head)
    body = box("v", spacing=None)
    col.addLayout(body)
    return card, body


class HomeScreen(QWidget):
    def __init__(self, ctx: Any, tab: Any, choose: Callable[[Any, Optional[str]], Any], open_file: Callable[[], Any],
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.tab = tab
        self._choose = choose
        self.owner = Owner(f"home of tab {tab.id}")
        self.setObjectName("home")
        outer = box("v", spacing=None, parent=self)
        scroll = QScrollArea()
        scroll.setObjectName("homeScroll")
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)
        inner = QWidget()
        inner.setObjectName("homeInner")
        scroll.setWidget(inner)
        centre = QHBoxLayout(inner)
        pad = METRICS["home_pad"]
        centre.setContentsMargins(pad, pad, pad, pad)
        column = QWidget()
        column.setMaximumWidth(METRICS["home_width"])
        centre.addStretch(1)
        centre.addWidget(column, 100)
        centre.addStretch(1)
        col = box("v", spacing="home_pad", parent=column)

        head = box("v", spacing="gap")
        head.addWidget(label("cendat", heading="1", name="homeTitle"))
        head.addWidget(label("Start a query: build one, open a recent or saved one, or try a sample.", muted=True))
        start = box("h", spacing="gap")
        self.new_query = button("New query", name="newQuery", role="primary",
                                tip="An empty query: type a product, vintages, places and variables")
        self.new_query.clicked.connect(lambda: self._choose(None, None))
        start.addWidget(self.new_query)
        start.addStretch(1)
        head.addLayout(start)
        col.addLayout(head)

        modes = box("h", spacing="pad_wide")
        self.guided = ModeCard("guided", *GUIDED)
        self.guided.setEnabled(False)
        self.guided.setToolTip(plain_tip("The guided mode comes in a later version."))
        self.workbench = ModeCard("workbench", *WORKBENCH)
        self.workbench.clicked.connect(lambda: self._choose(None, None))
        modes.addWidget(self.guided, 1)
        modes.addWidget(self.workbench, 1)
        col.addLayout(modes)

        lists = box("h", spacing="pad_wide")
        recent_card, self.recent_box = _card("Recent queries", "recentCard")
        saved_card, self.saved_box = _card("Saved queries", "savedCard")
        lists.addWidget(recent_card, 5)
        lists.addWidget(saved_card, 4)
        col.addLayout(lists)

        samples_card, samples_box = _card("Sample queries", "samplesCard")
        self.sample_buttons = []
        for k, sample in enumerate(ctx.samples):
            b = button(f"{sample.title}\n{sample.detail}", name=f"sample{k}", role="item")
            b.clicked.connect(lambda _=False, s=sample: self._choose(s.query, s.name))
            samples_box.addWidget(b)
            self.sample_buttons.append(b)
        if not ctx.samples:
            samples_box.addWidget(self._empty("No samples."))
        col.addWidget(samples_card)

        foot = box("h", spacing="gap")
        self.open_button = button("Open a query file…", name="openFile")
        self.open_button.clicked.connect(open_file)
        foot.addWidget(self.open_button)
        foot.addWidget(label("A query file (.cendat.json) opens here; nothing in it runs until you press Run.",
                             muted=True, small=True), 1)
        col.addLayout(foot)
        col.addStretch(1)
        self.recent_items: list = []
        self.saved_items: list = []
        self._fill(self.recent_box, [], "Loading…")
        self._fill(self.saved_box, [], "Loading…")
        self.reload()

    @staticmethod
    def _empty(text: str) -> QWidget:
        widget = label(text, muted=True, wrap=True)
        widget.setContentsMargins(METRICS["pad"], METRICS["pad"], METRICS["pad"], METRICS["pad"])
        return widget

    def _fill(self, layout: Any, entries: list, empty: str, current: Optional[list] = None) -> list:
        """Show ``entries`` (text, action) in ``layout``. When the texts are
        the ones already shown, the buttons are kept as they are: a press and
        its release that straddle a reload still make one click."""
        if current and [b.text() for b in current] == [text for text, _ in entries]:
            for b, (_text, action) in zip(current, entries):
                b.clicked.disconnect()
                b.clicked.connect(action)
            return current
        while layout.count():
            item = layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        buttons = []
        for text, action in entries:
            b = button(text, role="item")
            b.clicked.connect(action)
            layout.addWidget(b)
            buttons.append(b)
        if not entries:
            layout.addWidget(self._empty(empty))
        return buttons

    def reload(self) -> None:
        """Read the recent and saved queries (as jobs)."""
        ctx = self.ctx
        recents_file = ctx.layout.recents_file
        library = ctx.library

        def read(_token: Any) -> tuple:
            recents = load_recents(recents_file)
            items = library.items() if library is not None else []
            return recents, items

        ctx.jobs.submit("home lists", read, self._listed, owner=self.owner)

    def _listed(self, outcome: Outcome) -> None:
        if outcome.error is not None:
            text = f"Could not be read: {describe(outcome.error)}"
            self.recent_items = self._fill(self.recent_box, [], text)
            self.saved_items = self._fill(self.saved_box, [], text)
            return
        recents, items = outcome.value
        entries = []
        for r in recents:
            d = describe_query(r.query)
            title = f"{d['variables']}\n{d['product']} {d['vintages']} · {d['geographies']} · run {r.run_at:%Y-%m-%d %H:%M}"
            entries.append((title, lambda _=False, q=r.query: self._choose(q, None)))
        self.recent_items = self._fill(self.recent_box, entries, "No recent queries yet: queries you run appear here.",
                                       self.recent_items)
        saved = [(f"{item.name}\nsaved {item.saved_at:%Y-%m-%d}" + (" · with results" if item.results_present else ""),
                  lambda _=False, i=item.id: self._open_saved(i)) for item in items]
        note = self.ctx.library_problem or "No saved queries yet."
        self.saved_items = self._fill(self.saved_box, saved, note, self.saved_items)

    def _open_saved(self, item_id: str) -> None:
        library = self.ctx.library

        def read(_token: Any) -> Any:
            return library.open_query(item_id)

        def done(outcome: Outcome) -> None:
            if outcome.error is None:
                self._choose(outcome.value.query, None)

        self.ctx.jobs.submit("open saved", read, done, owner=self.owner)

    def dispose(self) -> None:
        self.owner.close()

