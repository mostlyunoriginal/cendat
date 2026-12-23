"""The query pane: a tab's query in four fields. Qt.

Product, vintages, geographies and variables, read-only for now: the query
builder replaces this pane's insides later, through the same
:meth:`QueryPane.set_query`. :func:`cendat_gui.querytext.describe_query`
(no Qt) says the query in those four fields.
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtWidgets import QGridLayout, QLineEdit, QWidget

from ..querytext import FIELDS, describe_query
from ..shell.widgets import box, label, plain_tip
from ..theme.tokens import METRICS

class QueryPane(QWidget):
    """The four fields, filled from a query (read-only in this version)."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("queryFields")
        col = box("v", spacing="gap", parent=self)
        grid = QGridLayout()
        grid.setHorizontalSpacing(METRICS["gap"])
        grid.setVerticalSpacing(METRICS["gap"])
        self.fields: dict = {}
        for row, (key, title) in enumerate(FIELDS):
            name = label(title, small=True, muted=True)
            field = QLineEdit()
            field.setObjectName(f"field-{key}")
            field.setReadOnly(True)
            field.setPlaceholderText("—")
            grid.addWidget(name, row, 0)
            grid.addWidget(field, row, 1)
            self.fields[key] = field
        grid.setColumnStretch(1, 1)
        col.addLayout(grid)
        self.note = label("The query builder comes in a later version; this pane shows the tab's query.", wrap=True,
                          small=True, muted=True, name="queryNote")
        col.addWidget(self.note)

    def set_query(self, query: Any) -> None:
        for key, text in describe_query(query).items():
            field = self.fields[key]
            field.setText(text)
            field.setToolTip(plain_tip(text))
            field.setCursorPosition(0)
