"""The only Qt in the boundary between the engine and the window.

A :class:`Wakeup` turns "a wake-up was requested", from any thread, into one
call of a drain function on the thread the object lives in (the window's).
Requests made before the drain runs make one drain: a flag is set by the
first request and cleared just before the drain, so a request that arrives
during the drain makes exactly one more.
"""

from __future__ import annotations

import threading
from typing import Callable, Optional

from PySide6.QtCore import QObject, Qt, Signal


class Wakeup(QObject):
    """One queued signal per tab. :meth:`request` is safe from any thread;
    ``drain`` runs on the thread that owns this object."""

    _wake = Signal()

    def __init__(self, drain: Optional[Callable[[], object]] = None, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._drain = drain
        self._lock = threading.Lock()
        self._pending = False
        self._closed = False
        self.requests = 0
        self.drains = 0
        self._wake.connect(self._on_wake, Qt.ConnectionType.QueuedConnection)

    def set_drain(self, drain: Callable[[], object]) -> None:
        self._drain = drain

    def request(self) -> None:
        """Ask for one drain. Cheap; never blocks; harmless after
        :meth:`close` (the tab is gone)."""
        with self._lock:
            self.requests += 1
            if self._pending or self._closed:
                return
            self._pending = True
        try:
            self._wake.emit()
        except RuntimeError:  # the Qt object is already deleted: the tab is gone
            pass

    def _on_wake(self) -> None:
        with self._lock:
            self._pending = False
            if self._closed:
                return
            drain = self._drain
        self.drains += 1
        if drain is not None:
            drain()

    def close(self) -> None:
        """No more drains; later requests are ignored."""
        with self._lock:
            self._closed = True
