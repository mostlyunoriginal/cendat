"""What a person sees while the helper fetches data: the reporter.

A :class:`Reporter` receives, for each blocking ``get_data`` of
:class:`cendat.helper.CenDatHelper`, the query about to run
(:meth:`Reporter.begin`) and then the run's events (:meth:`Reporter.event`,
see :mod:`cendat.contracts.events`). The base class does nothing; subclass
it to send the account anywhere.

:class:`ConsoleReporter`, the helper's default, writes plain lines of text:

* one line saying what is being requested: the products, the levels, how
  many variables or which groups, and the scope;
* a line for each phase of the run, and one when the plan is ready (how
  many requests), followed by each of the plan's warnings;
* each notice (a remark that is not a failure);
* a closing summary in a user's terms: how many rows, and what is
  missing (parts of the query without data, requests that failed, rows
  without boundaries), or why the run failed;
* with ``verbose=True`` only, a line per request (named by its work id)
  as each attempt finishes, and a line saying how many such lines were
  dropped when the run outpaced delivery.

Nothing it writes holds a time, so the same run reads the same every time,
and its own words are plain ASCII: only names that come from the service
or the query can hold other characters.

**It never breaks a run or a program.** It writes only text its stream can
encode: a stream in cp1252 or ASCII gets a replacement character where a
name has a letter it cannot hold, never an exception. A stream that is
closed, missing (``sys.stdout`` is None in a windowed program) or that
fails to write is skipped silently. The helper catches anything a reporter
raises, logs it once to the ``cendat`` logger, and carries on.

**It never writes the key.** What it writes comes from the query (which an
engine refuses when it holds the key, before anything is reported) and
from events (whose texts the engine has already searched for its keys).

The library logs to the ``cendat`` logger (the helper to
``cendat.helper``) and installs no handler: what happens to those records
is the application's choice. Nothing in the engine prints.
"""

from __future__ import annotations

import sys
import threading
from typing import Any, Optional

from cendat.contracts import (
    AttemptFinished,
    Event,
    EventsDropped,
    Group,
    Notice,
    PhaseChanged,
    PlanReady,
    Query,
    RetryScheduled,
    RunFinished,
    RunState,
    ThrottleChanged,
    Variables,
)

__all__ = ["DEFAULT", "ConsoleReporter", "Reporter", "describe_query", "event_line", "write_text"]

#: The most products, levels or names one line lists before it counts the rest.
LIST_SHOWN = 5
#: The longest line the console reporter writes, in characters.
LINE_LIMIT = 400


class _Default:
    """The marker of the default reporter (a :class:`ConsoleReporter` on
    ``sys.stdout``), so that ``reporter=None`` can mean silence."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "DEFAULT"

    def __reduce__(self) -> str:
        return "DEFAULT"


#: ``reporter=DEFAULT`` (the helper's default) is a :class:`ConsoleReporter`
#: writing to ``sys.stdout``.
DEFAULT = _Default()


class Reporter:
    """What receives the account of a blocking call. Every method does
    nothing here; a subclass overrides what it needs.

    The helper calls :meth:`begin` on the calling thread once the run has
    been accepted by the engine, then :meth:`event` for each event of the
    run, in order, never two at once (the engine's delivery thread, or the
    calling thread for the events that arrived before :meth:`begin`
    returned). A method must not block for long: it holds up the delivery
    of the run's later events. Anything it raises is caught and logged."""

    def begin(self, query: Query) -> None:
        """A run of ``query`` is starting."""

    def event(self, event: Event, *, verbose: bool = False) -> None:
        """One event of the run; ``verbose`` is the call's own flag."""


class ConsoleReporter(Reporter):
    """The default reporter: plain lines of text on ``stream`` (see the
    module docstring). ``stream`` None means ``sys.stdout`` as it is at the
    moment of each write, so a redirected or replaced ``sys.stdout`` is
    followed, and a missing one (None) is silence. Safe to share between
    helpers and threads: a line is written whole."""

    def __init__(self, stream: Any = None) -> None:
        self._stream = stream
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return "ConsoleReporter(sys.stdout)" if self._stream is None else f"ConsoleReporter({type(self._stream).__name__})"

    @property
    def stream(self) -> Any:
        """Where the next line goes (None: nowhere)."""
        return self._stream if self._stream is not None else sys.stdout

    def begin(self, query: Query) -> None:
        self.write(describe_query(query))

    def event(self, event: Event, *, verbose: bool = False) -> None:
        line = event_line(event, verbose=verbose)
        if line is not None:
            self.write(line)

    def write(self, line: str) -> None:
        """Write one line (a newline is added), as :func:`write_text` does."""
        with self._lock:
            write_text(self.stream, line + "\n")


def write_text(stream: Any, text: str) -> bool:
    """Write ``text`` to ``stream`` as far as it can hold it, and flush.

    Characters the stream's encoding cannot represent are replaced (``?``
    for most encodings), so a cp1252 or ASCII console never raises. Nothing
    happens when ``stream`` is None, closed, or fails to write: the result
    says whether the text was written. Never raises an ``Exception``."""
    if stream is None:
        return False
    try:
        if getattr(stream, "closed", False):
            return False
        encoding = getattr(stream, "encoding", None)
        if isinstance(encoding, str) and encoding:
            try:
                text.encode(encoding)
            except UnicodeEncodeError:
                text = text.encode(encoding, "replace").decode(encoding, "replace")
            except LookupError:  # an encoding Python does not know: keep to ASCII
                text = text.encode("ascii", "replace").decode("ascii")
        stream.write(text)
        flush = getattr(stream, "flush", None)
        if flush is not None:
            flush()
        return True
    except Exception:  # noqa: BLE001 - a console that cannot be written to is skipped
        return False


# --------------------------------------------------------------------------
# The lines
# --------------------------------------------------------------------------


def _clip(text: str, limit: int = LINE_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _listed(items: list, noun: str) -> str:
    shown = ", ".join(items[:LIST_SHOWN])
    more = len(items) - LIST_SHOWN
    return f"{shown} and {more} more {noun}" if more > 0 else shown


def _plural(n: int, one: str, many: Optional[str] = None) -> str:
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def describe_query(query: Query) -> str:
    """The one line that says what a query requests: its products, its
    levels, how many variables (or which groups), and its scope."""
    products = list(dict.fromkeys(str(t.product) for t in query.targets))
    levels = list(dict.fromkeys(f"{t.level.name} ({t.level.sumlev})" if t.level.sumlev else t.level.name for t in query.targets))
    groups = list(dict.fromkeys(t.measures.name for t in query.targets if isinstance(t.measures, Group)))
    names = list(dict.fromkeys(n for t in query.targets if isinstance(t.measures, Variables) for n in t.measures.names))
    parts = [f"Requesting from {_listed(products, 'products')}"]
    parts.append(f"at {_listed(levels, 'levels')}")
    if groups:
        parts.append(f"{'group' if len(groups) == 1 else 'groups'} {_listed(groups, 'groups')}")
    if names:
        parts.append(_plural(len(names), "variable"))
    scope = "the nation" if all(not c.where and c.levels is None for c in query.scope) else " or ".join(
        c.describe() for c in query.scope[:LIST_SHOWN]
    ) + (f" or {len(query.scope) - LIST_SHOWN} more clauses" if len(query.scope) > LIST_SHOWN else "")
    extras = [name for name, on in (("names", query.options.names), ("identifiers", query.options.geoids),
                                    ("attributes", query.options.attributes), ("boundaries", query.options.geometry)) if on]
    line = ", ".join(parts) + f", within {scope}"
    if extras:
        line += f", with {', '.join(extras)}"
    return _clip(line + ".")


def _summary_line(event: RunFinished) -> str:
    if event.state == RunState.FAILED:
        first = event.issues[0].message if event.issues else "the run was refused"
        more = len(event.issues) - 1
        return _clip(f"Failed: {first}" + (f" (and {more} more)" if more > 0 else ""))
    s = event.summary
    word = {RunState.COMPLETED: "complete", RunState.INCOMPLETE: "incomplete", RunState.CANCELLED: "cancelled"}.get(
        event.state, event.state.name.lower())
    if s is None:
        return f"Finished: {word}."
    parts = [_plural(s.rows, "row")]
    if s.empty:
        parts.append(f"{_plural(s.empty, 'part')} of the query with no rows")
    if s.unresolved:
        parts.append(f"{_plural(s.unresolved, 'part')} of the query without data")
    if s.work_unresolved:
        parts.append(f"{_plural(s.work_unresolved, 'request')} failed")
    if s.geometry_unresolved or s.rows_without_geometry:
        parts.append(f"{_plural(s.rows_without_geometry, 'row')} without boundaries")
    return _clip(f"Finished: {word}. " + "; ".join(parts) + ".")


def event_line(event: Event, *, verbose: bool = False) -> Optional[str]:
    """The console line for ``event``, or None when it has none (progress,
    and the per-request events unless ``verbose``)."""
    if isinstance(event, PhaseChanged):
        return f"  Phase: {event.phase}"
    if isinstance(event, PlanReady):
        line = f"  Planned {_plural(event.requests_exact, 'request')}"
        if event.requests_estimated > event.requests_exact:
            line += f" (up to {event.requests_estimated:,} if the replies call for more)"
        lines = [line + "."]
        lines.extend(_clip(f"  Warning: {w.message}") for w in event.warnings)
        return "\n".join(lines)
    if isinstance(event, Notice):
        return _clip(f"  Notice: {event.issue.message}")
    if isinstance(event, RunFinished):
        return _summary_line(event)
    if not verbose:
        return None
    if isinstance(event, AttemptFinished):
        line = f"    {event.work_id} attempt {event.attempt}: {event.outcome}"
        if event.status is not None:
            line += f", status {event.status}"
        if event.rows is not None:
            line += f", {_plural(event.rows, 'row')}"
        return line
    if isinstance(event, RetryScheduled):
        return _clip(f"    {event.work_id} will be tried again ({event.reason})")
    if isinstance(event, ThrottleChanged):
        line = f"No limit on requests at once to {event.host}" if event.limit is None else (
            f"At most {event.limit} requests at once to {event.host}")
        if event.pause is not None:
            line += f", none for {event.pause:.1f} s"
        return _clip(f"    {line} ({event.reason})")
    if isinstance(event, EventsDropped):
        return f"    ({_plural(event.count, 'request line')} not shown: the run outpaced the console)"
    return None
