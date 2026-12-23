"""Small widget helpers shared by the shell and the panels. Qt.

They set object names and properties only; every colour, size and font
comes from the theme's style sheet (:mod:`cendat_gui.theme.apply`), and
spacings from :data:`cendat_gui.theme.tokens.METRICS`.
"""

from __future__ import annotations

import html
from typing import Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QBoxLayout, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ..theme.tokens import METRICS


def set_props(widget: Any, **props: Any) -> Any:
    for key, value in props.items():
        widget.setProperty(key, value)
    return widget


def repolish(widget: QWidget) -> None:
    """Restyle after a property changed."""
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def label(text: str = "", *, name: Optional[str] = None, wrap: bool = False, selectable: bool = False,
          **props: Any) -> QLabel:
    """A label that shows its text as plain text, always: Qt would otherwise
    guess rich text from the content, and labels show text that came from
    outside (a query file, an archive, the service, a file name). The one
    label with a link is the key dialog's, built from the app's own
    constant."""
    widget = QLabel()
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setOpenExternalLinks(False)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
    widget.setText(text)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(wrap)
    if selectable:
        widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return set_props(widget, **{k: v for k, v in props.items() if v is not None})


def button(text: str, *, name: Optional[str] = None, role: Optional[str] = None, tip: Optional[str] = None) -> QPushButton:
    widget = QPushButton(text)
    if name:
        widget.setObjectName(name)
    if role:
        widget.setProperty("role", role)
    if tip:
        widget.setToolTip(plain_tip(tip))
    return widget


def plain_tip(text: Optional[str]) -> str:
    """A tooltip that shows ``text`` literally. Qt guesses rich text in a
    tooltip from its content, so text from outside is escaped and marked
    as rich text explicitly: every character then shows as itself."""
    if not text:
        return ""
    return "<qt>" + html.escape(str(text)).replace("\n", "<br>") + "</qt>"


def box(kind: str = "v", *, margin: Optional[str] = None, spacing: Optional[str] = "gap",
        parent: Optional[QWidget] = None) -> QBoxLayout:
    """A box layout with the theme's spacing; ``margin`` names a metric
    (``pad``, ``pad_wide``…) or is None for none."""
    layout: QBoxLayout = QVBoxLayout(parent) if kind == "v" else QHBoxLayout(parent)
    m = METRICS[margin] if margin else 0
    layout.setContentsMargins(m, m, m, m)
    layout.setSpacing(METRICS[spacing] if spacing else 0)
    return layout


class Notice(QFrame):
    """A line of news across a pane: ``info``, ``warn`` or ``bad``, with
    room for buttons at its end. Hidden while it has nothing to say."""

    def __init__(self, name: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName(name)
        self.setProperty("notice", "info")
        row = box("h", spacing="gap", parent=self)
        row.setContentsMargins(METRICS["pad"], METRICS["gap"], METRICS["pad"], METRICS["gap"])
        self.text = label("", wrap=True, selectable=True, name=f"{name}Text")
        row.addWidget(self.text, 1)
        self.buttons = box("h", spacing="gap")
        row.addLayout(self.buttons)
        self.hide()

    def say(self, text: Optional[str], kind: str = "info") -> None:
        if not text:
            self.text.setText("")
            self.hide()
            return
        if self.property("notice") != kind:
            self.setProperty("notice", kind)
            repolish(self)
            repolish(self.text)
        self.text.setText(text)
        self.show()

    def add_button(self, widget: QWidget) -> QWidget:
        self.buttons.addWidget(widget)
        return widget
