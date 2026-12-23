"""The query pane's field: a head, chips, an input with its suggestions in a
list directly under it. Qt.

Everything shown can come from the service or a file: labels are plain
text (:func:`~cendat_gui.shell.widgets.label`), tooltips go through
:func:`~cendat_gui.shell.widgets.plain_tip`, list items are plain text.
The suggestion list is a widget inside the pane, never a pop-up window: it
works offscreen and never takes the focus from the input (it accepts no
focus). Keys in the input: Down and Up move in the list, Enter takes the
suggestion, Escape closes the list, Backspace in an empty input removes the
last chip.

**Refreshing.** :meth:`FieldBox.set_chips` rebuilds the chips only when what
they show changed, and never while a chip's button is held down (the
rebuild waits for the next refresh); the input's text and caret are never
touched by a refresh.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import QAbstractItemView, QFrame, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton, \
    QSizePolicy, QToolButton, QWidget

from ..shell.widgets import FlowLayout, box, label, plain_tip, repolish
from ..theme.tokens import METRICS


#: How long one refresh may spend making new chips (seconds); the rest are
#: made in the next turns of the event loop.
CHIP_BUDGET = 0.004


@dataclass(frozen=True)
class ChipSpec:
    """One chip: ``key`` identifies it; ``code`` (shown monospaced) and
    ``text``; ``kind`` styles it (``plain``, ``variable``, ``bad``,
    ``toggle``); ``remove`` names its remove control (None: none);
    ``checked`` for a toggle chip; ``tip`` its tooltip."""

    key: Any
    code: str = ""
    text: str = ""
    kind: str = "plain"
    remove: Optional[str] = None
    checked: bool = False
    tip: str = ""
    action: str = ""  # the accessible name of a chip that is itself a button


class SuggestInput(QLineEdit):
    """A field's input. ``on_key(key, text)`` sees Down, Up, Enter, Escape
    and Backspace first; it returns True when it used the key."""

    KEYS = (Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape, Qt.Key.Key_Backspace)

    def __init__(self, on_key: Callable[[Any, str], bool], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._on_key = on_key

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802 - Qt's name
        if event.key() in self.KEYS and event.modifiers() in (Qt.KeyboardModifier.NoModifier,
                                                             Qt.KeyboardModifier.KeypadModifier):
            if self._on_key(event.key(), self.text()):
                event.accept()
                return
        super().keyPressEvent(event)


class ElidedLabel(QLabel):
    """A one-line plain-text label that, given less width than its text
    needs, shows the text cut short with an ellipsis ("…")
    rather than clipped. :attr:`full` is the whole text, which is also its
    accessible name."""

    def __init__(self) -> None:
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setOpenExternalLinks(False)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.full = ""

    def set_full(self, text: str) -> None:
        if text == self.full:
            return
        self.full = text
        self.setAccessibleName(text)
        self.updateGeometry()
        self._fit()

    def _fit(self) -> None:
        metrics = self.fontMetrics()
        room = self.contentsRect().width()
        shown = self.full if metrics.horizontalAdvance(self.full) <= room else \
            metrics.elidedText(self.full, Qt.TextElideMode.ElideRight, room)
        if self.text() != shown:
            super().setText(shown)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        m = self.contentsMargins()
        return QSize(self.fontMetrics().horizontalAdvance(self.full) + m.left() + m.right() + 1,
                     super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        m = self.contentsMargins()
        return QSize(self.fontMetrics().horizontalAdvance("…") + m.left() + m.right(), super().minimumSizeHint().height())

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt's name
        super().resizeEvent(event)
        self._fit()


def _shape(spec: ChipSpec) -> tuple:
    """What a chip is made of: a chip whose shape changes is made again;
    any other change is made in place."""
    return (spec.kind, bool(spec.action), bool(spec.code), bool(spec.text), bool(spec.remove))


class Chip(QFrame):
    """A chosen value: its code and text (or one button that opens it), and
    a remove control. Its style comes from ``kind``, set once here."""

    def __init__(self, spec: ChipSpec, on_remove: Callable[[ChipSpec], Any], on_press: Callable[[ChipSpec], Any]) -> None:
        super().__init__()
        self.spec = spec
        self.shape = _shape(spec)
        self.setObjectName("qchip")
        self.setProperty("kind", spec.kind)
        row = box("h", spacing="chip_gap", parent=self)
        row.setContentsMargins(METRICS["gap"], 0, METRICS["chip_gap"] // 2, 0)
        self.button: Optional[QPushButton] = None
        self.code_label: Any = None
        self.text_label: Any = None
        if spec.action:
            b = QPushButton()
            b.setProperty("role", "plain")
            b.clicked.connect(lambda: on_press(self.spec))
            self.button = b
            row.addWidget(b)
        else:
            if spec.code:
                self.code_label = label("", mono=True)
                row.addWidget(self.code_label)
            if spec.text:
                self.text_label = ElidedLabel()  # cut with "…" when the chip is wider than its row
                row.addWidget(self.text_label)
        self.remove: Optional[QToolButton] = None
        if spec.remove:
            x = QToolButton()
            x.setText("×")
            x.setProperty("role", "chipx")
            x.clicked.connect(lambda: on_remove(self.spec))
            self.remove = x
            row.addWidget(x)
        self._show(spec)

    def update_spec(self, spec: ChipSpec) -> bool:
        """Show ``spec`` in place; False when its shape differs."""
        if _shape(spec) != self.shape:
            return False
        if spec != self.spec:
            self._show(spec)
        return True

    def _show(self, spec: ChipSpec) -> None:
        self.spec = spec
        if self.button is not None:
            text = " ".join(x for x in (spec.code, spec.text) if x)
            if self.button.text() != text:
                self.button.setText(text)
            self.button.setAccessibleName(spec.action)
        if self.code_label is not None and self.code_label.text() != spec.code:
            self.code_label.setText(spec.code)
        if self.text_label is not None:
            self.text_label.set_full(spec.text)
        self.setAccessibleName(" ".join(x for x in (spec.code, spec.text) if x))
        if self.remove is not None:
            self.remove.setAccessibleName(spec.remove)
            self.remove.setToolTip(plain_tip(spec.remove))
        self.setToolTip(plain_tip(spec.tip))

    def held(self) -> bool:
        return any(b is not None and b.isDown() for b in (self.button, self.remove))

    def focused(self) -> bool:
        return any(b is not None and b.hasFocus() for b in (self.button, self.remove))


class ToggleChip(QPushButton):
    """A vintage the family has: a chip that is on or off."""

    def __init__(self, spec: ChipSpec, on_press: Callable[[ChipSpec], Any]) -> None:
        super().__init__()
        self.spec = spec
        self.shape = _shape(spec)
        self.setProperty("role", "chip")
        self.setCheckable(True)
        self.clicked.connect(lambda: on_press(self.spec))
        self._show(spec)

    def update_spec(self, spec: ChipSpec) -> bool:
        if _shape(spec) != self.shape:
            return False
        if spec != self.spec:
            self._show(spec)
        return True

    def _show(self, spec: ChipSpec) -> None:
        self.spec = spec
        text = spec.text or spec.code
        if self.text() != text:
            self.setText(text)
        if self.isChecked() != spec.checked:
            self.setChecked(spec.checked)
        self.setAccessibleName(spec.action or spec.text)
        self.setToolTip(plain_tip(spec.tip))

    def held(self) -> bool:
        return self.isDown()

    def focused(self) -> bool:
        return self.hasFocus()


class FieldBox(QFrame):
    """One field of the pane (see the module docstring). ``owner`` gets
    ``key(field, key, text)``, ``remove(field, spec)``, ``press(field,
    spec)``, ``typed(field, text)`` and ``take(field, value)``, and, when it
    has one, ``chips_made(field)`` after chips were made in a later turn."""

    def __init__(self, field: str, title: str, placeholder: str, owner: Any) -> None:
        super().__init__()
        self.field = field
        self.owner = owner
        self.setObjectName(f"qf-{field}")
        self.setProperty("qf", True)
        self.setProperty("state", "unset")
        col = box("v", spacing="chip_gap", parent=self)
        col.setContentsMargins(METRICS["field_pad"], METRICS["gap"], METRICS["field_pad"], METRICS["gap"])
        head = box("h", spacing="gap")
        self.title = label(title, name=f"qfh-{field}", qfh=True)
        self.remark = label("", small=True, muted=True, name=f"remark-{field}")
        head.addWidget(self.title)
        head.addWidget(self.remark)
        head.addStretch(1)
        col.addLayout(head)
        self.need = label("", wrap=True, need="quiet", name=f"need-{field}")
        self.need.hide()
        col.addWidget(self.need)
        self.issue = label("", wrap=True, issue=True, selectable=True, name=f"issue-{field}")
        self.issue.hide()
        col.addWidget(self.issue)
        self.failure_row = QWidget()
        frow = box("h", spacing="gap", parent=self.failure_row)
        self.failure = label("", wrap=True, issue=True, selectable=True, name=f"failure-{field}")
        frow.addWidget(self.failure, 1)
        self.retry = QPushButton("Try again")
        self.retry.setObjectName(f"retry-{field}")
        self.retry.setProperty("role", "link")
        self.retry.setAccessibleName(f"Try reading again for {title}")
        self.retry.clicked.connect(lambda: owner.retry(field))
        frow.addWidget(self.retry)
        self.failure_row.hide()
        col.addWidget(self.failure_row)
        self.chips = QWidget()
        self.chips.setObjectName(f"chips-{field}")
        self.flow = FlowLayout(self.chips)
        col.addWidget(self.chips)
        self.chips.hide()
        self.input = SuggestInput(lambda key, text: owner.key(field, key, text))
        self.input.setObjectName(f"input-{field}")
        self.input.setPlaceholderText(placeholder)
        self.input.setAccessibleName(f"{title}: {placeholder}")
        self.input.textEdited.connect(lambda text: owner.typed(field, text))
        col.addWidget(self.input)
        self.list = QListWidget()
        self.list.setObjectName(f"suggest-{field}")
        self.list.setProperty("role", "suggest")
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setAccessibleName(f"Suggestions for {title}")
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.list.itemClicked.connect(self._clicked)
        self.list.hide()
        col.addWidget(self.list)
        self.extra = box("v", spacing="chip_gap")
        col.addLayout(self.extra)
        self.specs: tuple = ()
        self._pending: Optional[tuple] = None
        self.widgets: list = []
        self.suggestions: list = []
        self.rebuilds = 0
        self.made = 0  # chips made (tests: an update in place makes none)
        self.attached: Optional[tuple] = None
        self._rest: Optional[tuple] = None
        self._rest_asked = False
        #: When the pane's refresh began: one budget for making chips in
        #: every field of one refresh (None: this call's own).
        self.turn_started: Optional[float] = None

    # -- chips --------------------------------------------------------------------------

    def set_chips(self, specs: Any) -> bool:
        """Show ``specs``; False when a chip is held down (the change waits
        for the next refresh). Only what changed changes: a chip is kept by
        its key and updated in place, chips are added and removed one at a
        time, and the field does not repaint until the batch is done."""
        specs = tuple(specs)
        if self._rest is not None and specs != self._rest:
            self._rest = None  # a newer list replaces the one still being made
        if specs == self.specs:
            self._pending = None
            return True
        if any(w.held() for w in self.widgets):
            self._pending = specs
            return False
        self._pending = None
        self.specs = specs
        self.rebuilds += 1
        focus_key = next((w.spec.key for w in self.widgets if w.focused()), None)
        old = {w.spec.key: w for w in self.widgets}
        wanted = {spec.key for spec in specs}
        self.chips.setUpdatesEnabled(False)
        try:
            if self.attached is not None:
                self.flow.removeWidget(self.attached[1])
            for key, w in list(old.items()):
                if key not in wanted:
                    self.flow.removeWidget(w)
                    w.hide()
                    w.deleteLater()
                    del old[key]
            widgets = []
            placed = []
            started = self.turn_started or time.perf_counter()
            deferred = False
            made_now = 0
            for spec in specs:
                w = old.get(spec.key)
                if w is not None and not w.update_spec(spec):
                    self.flow.removeWidget(w)
                    w.hide()
                    w.deleteLater()
                    del old[spec.key]
                    w = None
                if w is None:
                    if made_now and time.perf_counter() - started > CHIP_BUDGET:
                        # Making a widget is the costly part: the rest in
                        # the next turn of the event loop. At least one is
                        # made each call, so the field always gets there.
                        deferred = True
                        continue
                    w = self._make(spec)
                    self.made += 1
                    made_now += 1
                self.flow.place(w, len(widgets))
                widgets.append(w)
                placed.append(spec)
            if deferred:
                self._later(specs)
            shown = tuple(placed)
            for w in old.values():
                if w not in widgets:
                    self.flow.removeWidget(w)
                    w.hide()
                    w.deleteLater()
            self.widgets = widgets
            self.specs = shown
            self.chips.setVisible(bool(specs))
        finally:
            self.chips.setUpdatesEnabled(True)
        if self.attached is not None:
            self.attach(*self.attached)
        if focus_key is not None:
            again = next((w for w in self.widgets if w.spec.key == focus_key), None)
            if again is None:
                self.input.setFocus()
        self.flow.invalidate()
        return True

    def _later(self, specs: tuple) -> None:
        self._rest = specs
        if not self._rest_asked:
            self._rest_asked = True
            # The field is the timer's context: a field deleted before the
            # next turn (its tab closed) is not called.
            QTimer.singleShot(0, self, self._continue)

    def _continue(self) -> None:
        self._rest_asked = False
        self.turn_started = None
        rest, self._rest = self._rest, None
        if rest is not None:
            self.set_chips(rest)
            made = getattr(self.owner, "chips_made", None)
            if made is not None:
                made(self.field)  # the chips made in this turn take their place in the focus order

    @property
    def settling(self) -> bool:
        """Chips are still being made, a few each turn of the event loop."""
        return self._rest is not None

    def _make(self, spec: ChipSpec) -> Any:
        if spec.kind == "toggle":
            return ToggleChip(spec, lambda s: self.owner.press(self.field, s))
        return Chip(spec, lambda s: self.owner.remove(self.field, s), lambda s: self.owner.press(self.field, s))

    def attach(self, key: Any, widget: QWidget) -> None:
        """Show ``widget`` on a row of its own directly under the chip of
        ``key`` (a state's county list under that state); ``key`` None takes
        it away."""
        if key is None or self.chip(key) is None:
            if self.attached is not None:
                self.flow.removeWidget(self.attached[1])
                self.attached[1].hide()
            self.attached = None
            return
        widget.setProperty("fullrow", True)
        index = self.widgets.index(self.chip(key)) + 1
        self.flow.place(widget, index)
        self.attached = (key, widget)
        widget.show()

    @property
    def pending(self) -> bool:
        return self._pending is not None

    def chip(self, key: Any) -> Any:
        return next((w for w in self.widgets if w.spec.key == key), None)

    # -- the head --------------------------------------------------------------------------

    def set_state(self, filled: bool, remark: str = "", need: str = "", issues: Any = (), urgent: bool = False) -> None:
        """``need``: what the field still needs, muted while it is simply
        not chosen yet, in the warn colour when ``urgent`` (something the
        user asked for waits on it)."""
        state = "filled" if filled else "unset"
        if self.property("state") != state:
            self.setProperty("state", state)
            repolish(self)
            repolish(self.title)
        if self.remark.text() != remark:
            self.remark.setText(remark)
        tone = "urgent" if urgent and need else "quiet"
        if self.need.property("need") != tone:
            self.need.setProperty("need", tone)
            repolish(self.need)
        self._say(self.need, need)
        self._say(self.issue, "\n".join(issues))

    def set_failure(self, text: str) -> None:
        """A read this field needs failed: why, and "Try again"."""
        if self.failure.text() != text:
            self.failure.setText(text)
        self.failure_row.setVisible(bool(text))

    @staticmethod
    def _say(widget: Any, text: str) -> None:
        if widget.text() != text:
            widget.setText(text)
        if widget.isVisibleTo(widget.parentWidget()) != bool(text):
            widget.setVisible(bool(text))

    # -- suggestions --------------------------------------------------------------------------

    def set_suggestions(self, suggestions: Any, empty: str = "", more: str = "") -> None:
        """Show ``suggestions`` (best first, the first one current), or
        ``empty`` as a line that cannot be taken, and ``more`` as a last
        line that cannot be taken. The list's rows are reused: a keystroke
        changes their text, never makes the list again."""
        self.suggestions = list(suggestions)
        rows = []
        for s in self.suggestions:
            text = s.text + (f"\n{s.meta}" if s.meta else "")
            rows.append(("✓ " + text if s.on else text, s.text, not s.disabled))
        if not self.suggestions and empty:
            rows.append((empty, "", False))
        if more:
            rows.append((more, "", False))
        lst = self.list
        lst.setUpdatesEnabled(False)
        try:
            for i, (text, tip, enabled) in enumerate(rows):
                item = lst.item(i)
                if item is None:
                    item = QListWidgetItem()
                    lst.addItem(item)
                if item.text() != text:
                    item.setText(text)
                    item.setToolTip(plain_tip(tip))
                flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable if enabled else Qt.ItemFlag.NoItemFlags
                if item.flags() != flags:
                    item.setFlags(flags)
            while lst.count() > len(rows):
                lst.takeItem(lst.count() - 1)
            first = next((i for i, s in enumerate(self.suggestions) if not s.disabled), -1)
            if first >= 0:
                lst.setCurrentRow(first)
            else:
                lst.setCurrentRow(-1)
            shown = lst.count() > 0
            if shown:
                height = min(METRICS["suggest_max"], min(lst.count(), 8) * METRICS["suggest_row"] + METRICS["gap"])
                if lst.height() != height:
                    lst.setFixedHeight(height)
        finally:
            lst.setUpdatesEnabled(True)
        lst.setVisible(shown)

    def close_list(self) -> None:
        self.suggestions = []
        self.list.hide()

    @property
    def open(self) -> bool:
        return self.list.isVisible() and self.list.count() > 0

    def move(self, step: int) -> None:
        if not self.suggestions:
            return
        row = self.list.currentRow()
        n = len(self.suggestions)
        row = max(0, min(n - 1, (row if row >= 0 else -1) + step))
        while 0 <= row < n and self.suggestions[row].disabled:
            row += step
        if 0 <= row < n:
            self.list.setCurrentRow(row)

    def current(self) -> Any:
        row = self.list.currentRow()
        if 0 <= row < len(self.suggestions) and not self.suggestions[row].disabled:
            return self.suggestions[row]
        return None

    def _clicked(self, item: QListWidgetItem) -> None:
        row = self.list.row(item)
        if 0 <= row < len(self.suggestions) and not self.suggestions[row].disabled:
            self.owner.take(self.field, self.suggestions[row])
