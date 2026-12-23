"""Small widget helpers shared by the shell and the panels. Qt.

They set object names and properties only; every colour, size and font
comes from the theme's style sheet (:mod:`cendat_gui.theme.apply`), and
spacings from :data:`cendat_gui.theme.tokens.METRICS`.
"""

from __future__ import annotations

import html
from typing import Any, Optional

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtWidgets import QBoxLayout, QFrame, QHBoxLayout, QLabel, QLayout, QPushButton, QVBoxLayout, QWidget, \
    QWidgetItem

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


class FlowLayout(QLayout):
    """Widgets in rows that wrap at the layout's width (chips). Spacing
    from the theme's metrics."""

    def __init__(self, parent: Optional[QWidget] = None, spacing: str = "chip_gap") -> None:
        super().__init__(parent)
        self._items: list = []
        self._heights: dict = {}  # width -> height, until the layout changes
        self._gap = METRICS[spacing]
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: Any) -> None:  # noqa: N802 - Qt's name
        self._items.append(item)
        self._heights = {}

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> Any:  # noqa: N802 - Qt's name
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> Any:  # noqa: N802 - Qt's name
        self._heights = {}
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def place(self, widget: QWidget, index: int) -> None:
        """Put ``widget`` at ``index`` (adding it when it is not here);
        nothing moves when it is there already."""
        at = next((i for i, item in enumerate(self._items) if item.widget() is widget), -1)
        if at == index:
            return
        if at >= 0:
            item = self._items.pop(at)
        else:
            self.addChildWidget(widget)
            item = QWidgetItem(widget)
        self._items.insert(min(index, len(self._items)), item)
        self.invalidate()

    def expandingDirections(self) -> Any:  # noqa: N802 - Qt's name
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - Qt's name
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt's name
        cached = self._heights.get(width)
        if cached is not None:
            return cached
        m = self.contentsMargins()
        inner = QRect(0, 0, width - m.left() - m.right(), 0)
        height = self._heights[width] = self._place(inner, apply=False) + m.top() + m.bottom()
        return height

    def invalidate(self) -> None:
        self._heights = {}
        super().invalidate()

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802 - Qt's name
        super().setGeometry(rect)
        m = self.contentsMargins()
        self._place(rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom()), apply=True)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802 - Qt's name
        """As narrow as one chip's close control: a row wraps, and a chip
        wider than the row is cut to it, so the pane never grows sideways."""
        m = self.contentsMargins()
        height = max((item.sizeHint().height() for item in self._items), default=0)
        return QSize(METRICS["chip_close"] + m.left() + m.right(), height + m.top() + m.bottom())

    def _place(self, rect: QRect, apply: bool) -> int:
        x, y, line = rect.x(), rect.y(), 0
        right = rect.x() + max(rect.width(), 1)
        for item in self._items:
            if item.widget() is not None and item.widget().isHidden():
                continue
            if item.widget() is not None and item.widget().property("fullrow"):
                # A widget of its own row, the row's whole width (a chip's
                # opened part, under it).
                if line > 0:
                    x, y, line = rect.x(), y + line + self._gap, 0
                width = max(rect.width(), 1)
                w = item.widget()
                height = w.heightForWidth(width) if w.hasHeightForWidth() else item.sizeHint().height()
                height = max(height, item.minimumSize().height())
                if apply:
                    item.setGeometry(QRect(QPoint(x, y), QSize(width, height)))
                y += height + self._gap
                continue
            hint = item.sizeHint()
            width = min(hint.width(), max(rect.width(), 1))
            if x + width > right and line > 0:
                x, y, line = rect.x(), y + line + self._gap, 0
            if apply:
                item.setGeometry(QRect(QPoint(x, y), QSize(width, hint.height())))
            x += width + self._gap
            line = max(line, hint.height())
        return y + line - rect.y()
