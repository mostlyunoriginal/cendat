"""The question a change of product asks when something would be lost. Qt.

It names what would go (vintages, levels, tables and variables the new
family lacks) and what stays, with "Change" and "Keep the current
product". Nothing changes until "Change"; afterwards the pane's Undo
restores the query exactly. Every text is plain.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtWidgets import QDialog, QGridLayout, QWidget

from ..draft.words import change_lines
from ..shell.widgets import box, button, label
from ..theme.tokens import METRICS


class ChangeDialog(QDialog):
    def __init__(self, change: Any, answer: Callable[[bool], Any], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("changeDialog")
        self.setWindowTitle(f"Switch to {change.new}?")
        self.change = change
        self._answer = answer
        self._answered = False
        self.setMinimumWidth(METRICS["dialog_width"])
        col = box("v", margin="pad_wide", spacing="pad", parent=self)
        col.addWidget(label(f"Switch to {change.new}?", heading="2", name="changeTitle"))
        col.addWidget(label(f"This would drop part of the query, because {change.new} does not have everything it "
                            "holds. Nothing changes until you choose Change.", wrap=True, name="changeLead"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(METRICS["pad"])
        grid.setVerticalSpacing(METRICS["gap"])
        self.rows = []
        for r, (what, text, lost) in enumerate(change_lines(change)):
            grid.addWidget(label(what, muted=True, small=True), r, 0)
            row = label(text, wrap=True, selectable=True, name=f"changeRow{r}", **({"issue": True} if lost else {}))
            grid.addWidget(row, r, 1)
            self.rows.append((what, text, lost))
        grid.setColumnStretch(1, 1)
        col.addLayout(grid)
        col.addWidget(label("After the change, Undo restores the query exactly as it is now.", small=True, muted=True))
        actions = box("h", spacing="gap")
        actions.addStretch(1)
        self.keep_button = button("Keep the current product", name="changeKeep")
        self.change_button = button("Change", name="changeApply", role="primary")
        self.keep_button.clicked.connect(lambda: self._done(False))
        self.change_button.clicked.connect(lambda: self._done(True))
        actions.addWidget(self.keep_button)
        actions.addWidget(self.change_button)
        col.addLayout(actions)
        self.keep_button.setDefault(True)

    def _done(self, accept: bool) -> None:
        if self._answered:
            return
        self._answered = True
        self._answer(accept)
        self.accept() if accept else self.reject()

    def reject(self) -> None:  # Escape, the window's close: the product is kept
        if not self._answered:
            self._answered = True
            self._answer(False)
        super().reject()

    def dismiss(self) -> None:
        """The question no longer stands (answered elsewhere): close quietly."""
        self._answered = True
        super().reject()
