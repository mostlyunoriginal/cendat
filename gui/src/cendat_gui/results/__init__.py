"""The results strip's panels. Qt.

A panel is a :class:`Panel`: a widget made with the app's context and its
tab (:class:`~cendat_gui.tabs.Tab`), offering ``refresh(update)``, which
the tab's page calls after every drain of the tab with the controller's
:class:`~cendat_gui.controller.Update` (None when something else about the
tab changed). Panels do not poll and start no timers to look at the
engine; they never hold a run or a result, only what the tab hands out
(a reader, released when they are done).

:func:`panels` lists them in the strip's order. A later panel (Map, Split,
Tabulate, Python) is added here, without touching the page.
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtWidgets import QWidget


class Panel(QWidget):
    """Base of a results panel: ``key`` and ``title`` name it in the strip."""

    key = "panel"
    title = "Panel"

    def __init__(self, ctx: Any, tab: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.tab = tab
        self.setObjectName(f"panel-{self.key}")

    #: Something changed while the panel was hidden.
    dirty = False
    #: How many times the panel was refreshed (for tests).
    refreshes = 0

    def refresh(self, update: Any = None) -> None:
        """The tab changed (``update`` from its drain, or None). Called only
        while the panel is the visible one."""

    def note(self, update: Any = None) -> None:
        """The tab changed while the panel is hidden: remember it, cheaply
        (no drawing); the panel is refreshed once when it is shown."""
        self.dirty = True

    def shown(self) -> None:
        """The panel became the visible one."""

    def dispose(self) -> None:
        """The tab is closing: let go of everything held. Never waits."""


def panels() -> tuple:
    """The panel classes, in the strip's order."""
    from .log_panel import LogPanel
    from .table_panel import TablePanel

    return (TablePanel, LogPanel)
