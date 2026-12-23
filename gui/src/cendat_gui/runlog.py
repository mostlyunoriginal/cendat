"""A tab's request ledger as the window shows it. No Qt here.

:class:`RunLog` is fed, on the window's thread, with what each drain of the
tab's controller returned (:class:`~cendat_gui.controller.Update`): the
engine's events are hints, so the log is a display, never the truth of the
run (that is the run's own state and the result's coverage). It keeps:

* the newest :data:`MAX_ENTRIES` entries, one line per request attempt,
  retry scheduled, change of the shared limit, notice, and end of work;
* counts for the progress line: requests waiting to be retried, and the
  newest throttling the engine reported (a slowed host and its limit);
* how many events the engine or the queue dropped, so the log can say so.

It never holds an engine object: each entry is plain text and numbers.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Optional

from cendat.contracts import AttemptFinished, Notice, PlanReady, RetryScheduled, ThrottleChanged, WorkFinished

MAX_ENTRIES = 1000

#: How an attempt's outcome is said in the log.
OUTCOME_WORDS = {
    "ok": "answered",
    "empty": "answered, no rows",
}


@dataclass(frozen=True)
class Entry:
    """One line of the log. ``kind`` is ``attempt``, ``retry``, ``work``,
    ``throttle``, ``notice`` or ``plan``; ``outcome`` is a word the panel
    can style (``ok``, ``retrying``, ``failed``, ``info``)."""

    kind: str
    work: str
    text: str
    outcome: str = "info"


class RunLog:
    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self.entries: deque = deque(maxlen=max_entries)
        self.dropped = 0
        self.retrying: dict = {}  # work id -> attempt it waits to make
        self.throttle: Optional[tuple] = None  # (host, limit, reason)
        self.requests_planned: Optional[int] = None
        self.total_entries = 0

    def clear(self) -> None:
        """A new run begins."""
        self.entries.clear()
        self.dropped = 0
        self.retrying.clear()
        self.throttle = None
        self.requests_planned = None
        self.total_entries = 0

    def _add(self, entry: Entry) -> None:
        self.entries.append(entry)
        self.total_entries += 1

    def feed(self, update: Any) -> int:
        """Take a drain's events; returns how many entries were added."""
        before = self.total_entries
        self.dropped += getattr(update, "dropped", 0) or 0
        for event in getattr(update, "events", ()) or ():
            self._event(event)
        return self.total_entries - before

    def _event(self, event: Any) -> None:
        if isinstance(event, AttemptFinished):
            self.retrying.pop(event.work_id, None)
            word = OUTCOME_WORDS.get(event.outcome, event.outcome.replace("_", " "))
            parts = [f"attempt {event.attempt}: {word}"]
            if event.status is not None:
                parts.append(f"HTTP {event.status}")
            if event.rows is not None:
                parts.append(f"{event.rows:,} rows")
            parts.append(f"{event.seconds:.2f} s")
            style = "ok" if event.outcome in OUTCOME_WORDS else "failed"
            self._add(Entry("attempt", event.work_id, " · ".join(parts), style))
        elif isinstance(event, RetryScheduled):
            self.retrying[event.work_id] = event.attempt
            reason = event.reason.replace("_", " ") if event.reason else "no reason given"
            self._add(Entry("retry", event.work_id,
                            f"will try again (attempt {event.attempt}) in {event.delay:.1f} s: {reason}", "retrying"))
        elif isinstance(event, WorkFinished):
            self.retrying.pop(event.work_id, None)
            state = event.state.replace("_", " ")
            rows = "" if event.rows is None else f" · {event.rows:,} rows"
            limit = "" if event.limit is None else f" (limit: {event.limit.replace('_', ' ')})"
            style = "ok" if event.state in ("answered", "empty", "expanded") else "failed"
            self._add(Entry("work", event.work_id, f"{state}{rows}{limit}", style))
        elif isinstance(event, ThrottleChanged):
            self.throttle = (event.host, event.limit, event.reason)
            self._add(Entry("throttle", "", f"{event.host}: at most {event.limit} requests at a time ({event.reason})",
                            "retrying"))
        elif isinstance(event, Notice):
            self._add(Entry("notice", "", event.issue.message, "info"))
        elif isinstance(event, PlanReady):
            self.requests_planned = event.requests_exact + event.requests_estimated
            self._add(Entry("plan", "", f"planned: {event.work:,} pieces of work, about {self.requests_planned:,} requests",
                            "info"))

    @property
    def waiting_to_retry(self) -> int:
        return len(self.retrying)
