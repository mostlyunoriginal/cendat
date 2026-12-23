"""The Log panel: the run's requests with their outcomes. Qt.

It shows the tab's :class:`~cendat_gui.runlog.RunLog` (fed from the
controller's updates, never from engine objects held here), the newest
entries only: the list is bounded like the log itself.
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtWidgets import QListWidget, QListWidgetItem, QWidget

from ..shell.widgets import box, label
from . import Panel


class LogPanel(Panel):
    key = "log"
    title = "Log"

    def __init__(self, ctx: Any, tab: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(ctx, tab, parent)
        col = box("v", spacing=None, parent=self)
        self.summary = label("", name="logSummary", small=True, muted=True)
        self.summary.setContentsMargins(*(self._pad(),) * 4)
        self.list = QListWidget()
        self.list.setObjectName("log")
        self.list.setUniformItemSizes(True)
        col.addWidget(self.summary)
        col.addWidget(self.list, 1)
        self._seen = 0
        self.refresh()

    @staticmethod
    def _pad() -> int:
        from ..theme.tokens import METRICS

        return METRICS["gap"]

    def refresh(self, update: Any = None) -> None:
        log = self.tab.runlog
        if log.total_entries < self._seen:  # a new run cleared the log
            self.list.clear()
            self._seen = 0
        new = log.total_entries - self._seen
        if new > 0:
            entries = list(log.entries)[-min(new, len(log.entries)):]
            for entry in entries:
                where = f"{entry.work}  " if entry.work else ""
                item = QListWidgetItem(f"{where}{entry.text}")
                item.setData(256, entry.outcome)  # Qt.UserRole: how the line ends
                self.list.addItem(item)
            self._seen = log.total_entries
            excess = self.list.count() - log.entries.maxlen
            for _ in range(max(0, excess)):
                self.list.takeItem(0)
            self.list.scrollToBottom()
        shown = self.list.count()
        parts = [f"{log.total_entries:,} entries" + (f", the newest {shown:,} shown" if shown < log.total_entries else "")]
        if log.dropped:
            parts.append(f"{log.dropped:,} events were not delivered (the log is a hint; the result is the record)")
        if not log.total_entries:
            parts = ["No requests yet." if not self.tab.running else "Waiting for the first requests…"]
        self.summary.setText(" · ".join(parts))
