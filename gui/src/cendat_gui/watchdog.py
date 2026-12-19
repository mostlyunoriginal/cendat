"""A hang guard for non-interactive runs. No Qt imports.

``Watchdog(seconds).start()`` arms a daemon thread. If ``stop()`` has not been
called by then, it writes a header line, dumps every thread's stack with
``faulthandler`` and ends the process with ``os._exit(WATCHDOG_EXIT)``: a
status no legitimate run uses, so a hang can never pass for an ordinary
failure (status 1) or a crash.

A Python thread needs the GIL to run. For a hang that holds the GIL (stuck
inside a C call that never releases it), ``faulthandler``'s own C-level timer
is armed as a backstop 30 seconds later; it prints "Timeout (h:mm:ss)!" and
the stacks, and exits with status 1.
"""

from __future__ import annotations

import faulthandler
import os
import sys
import threading
from typing import TextIO

WATCHDOG_EXIT = 86
BACKSTOP_DELAY = 30.0


class Watchdog:
    def __init__(self, seconds: float, *, file: TextIO | None = None, exit_code: int = WATCHDOG_EXIT) -> None:
        self.seconds = seconds
        self.file = file
        self.exit_code = exit_code
        self._stop = threading.Event()
        self._armed = False

    def _stream(self) -> TextIO:
        return self.file if self.file is not None else sys.stderr

    def start(self) -> Watchdog:
        threading.Thread(target=self._watch, name="cendat-watchdog", daemon=True).start()
        faulthandler.dump_traceback_later(self.seconds + BACKSTOP_DELAY, exit=True, file=self._stream())
        self._armed = True
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._armed:
            faulthandler.cancel_dump_traceback_later()
            self._armed = False

    def _watch(self) -> None:
        if self._stop.wait(self.seconds):
            return
        stream = self._stream()
        try:
            stream.write(
                f"\n[watchdog] no result after {self.seconds:g} s; stacks of all threads follow; "
                f"exiting with status {self.exit_code}\n"
            )
            stream.flush()
            faulthandler.dump_traceback(file=stream, all_threads=True)
            stream.flush()
        finally:
            os._exit(self.exit_code)
