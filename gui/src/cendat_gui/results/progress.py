"""A tab's progress line: requests done of total, rows so far, what the
engine reports as slowed or being retried, and the state. Qt.

Fed from the tab (its controller's newest progress event, its run log's
counts and its badge) on every refresh; "Cancelling…" shows at once when
Cancel was pressed, before the engine's end state arrives.
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtWidgets import QProgressBar, QWidget

from ..shell.widgets import box, label
from ..tabs import BADGE_TEXT, RUNNING


def progress_text(tab: Any) -> tuple:
    """``(line, done, total)`` for the tab now; total 0 means unknown."""
    controller = tab.controller
    progress = controller.progress
    done = total = 0
    parts = []
    if tab.running:
        if controller.cancelling:
            state = "Cancelling…"
        elif getattr(controller, "starting", False):
            state = "Starting…"
        else:
            state = BADGE_TEXT[RUNNING]
    else:
        state = BADGE_TEXT.get(tab.badge, tab.badge)
    parts.append(state)
    if progress is not None:
        done, total = progress.done, progress.total
        approx = "about " if progress.estimated else ""
        parts.append(f"{done:,} of {approx}{total:,} requests")
        parts.append(f"{progress.rows:,} rows so far" if tab.running else f"{progress.rows:,} rows")
        if progress.failures:
            parts.append(f"{progress.failures:,} failed")
    elif tab.facts is not None and not tab.running:
        parts.append(f"{tab.facts.rows:,} rows")
    waiting = tab.runlog.waiting_to_retry
    if tab.running and waiting:
        parts.append(f"{waiting:,} waiting to be retried")
    if tab.running and tab.runlog.throttle is not None:
        host, limit, _reason = tab.runlog.throttle
        parts.append(f"slowed: {host} allows {limit} at a time")
    return " · ".join(parts), done, total


class ProgressView(QWidget):
    def __init__(self, tab: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.tab = tab
        self.setObjectName("progressBox")
        col = box("v", spacing="gap", parent=self)
        col.setContentsMargins(*(_pad(),) * 4)
        self.line = label("", name="progressText", small=True)
        self.bar = QProgressBar()
        self.bar.setObjectName("progressBar")
        self.bar.setTextVisible(False)
        col.addWidget(self.line)
        col.addWidget(self.bar)
        self.refresh()

    def refresh(self) -> None:
        tab = self.tab
        text, done, total = progress_text(tab)
        self.line.setText(text)
        if tab.running and total == 0:
            self.bar.setRange(0, 0)  # busy, no total yet
        else:
            self.bar.setRange(0, max(total, 1))
            self.bar.setValue(done if total else (1 if tab.facts is not None else 0))
        self.bar.setVisible(tab.running or tab.controller.progress is not None)
        self.setVisible(tab.running or tab.controller.progress is not None or tab.facts is not None)


def _pad() -> int:
    from ..theme.tokens import METRICS

    return METRICS["pad"]
