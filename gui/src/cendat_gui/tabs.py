"""The open tabs: their order, the active one, and what the session keeps
of them. No Qt here.

A :class:`Tab` is one query and its result: a stable id (the name of its
folder under ``session/``), a name, the screen it shows (its home screen or
its page), a :class:`~cendat_gui.controller.TabController` that owns its
run and result, a :class:`~cendat_gui.runlog.RunLog`, the badge the tab
strip shows, plain facts about its current result, and a message for the
user when something needs saying.

:class:`Tabs` holds them in order and keeps the session:

* **The session is written on every change of tab state** through the
  store's :class:`~cendat_gui.store.session.SessionWriter` (off the window's
  thread, newest state wins). A tab is in the session from the moment it is
  opened, so a process killed right after still finds it at the next start.
* **A run that ends with data** has its result saved as the tab's working
  archive, as one of the controller's jobs (it holds a reader on the
  result), on the app's pool. The store builds the new archive beside the
  old one and swaps it in only once it is complete; the session names the
  new archive's query digest once the save has finished.
* **Restore** (:meth:`Tabs.restore`) reads the session as a job; each tab
  comes back with its query, its badge, a message when its results could
  not be read, and ``interrupted`` when a run was in flight. Its result is
  loaded lazily, the first time it is shown (:meth:`Tabs.ensure_loaded`),
  again as a job; a result whose tab has gone meanwhile is closed.
* **Closing a tab** removes it from the session at once, closes its
  controller (cancelling a run, never waiting), and, as a job, waits for
  the run's end and the tab's archive work before deleting its folder.

Every method is called on the window's thread. Work that blocks goes
through the context's :class:`~cendat_gui.jobs.JobRunner`.
"""

from __future__ import annotations

import dataclasses
import logging
import secrets
import threading
import time
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from cendat.contracts import CendatError, RunState

from .controller import ControllerError, TabController
from .draft.reads import Reads
from .draft.tabdraft import TabDraft
from .errors import describe, failure_text, needs_key
from .jobs import Outcome, Owner
from .runlog import RunLog
from .store import StoreError, atomic
from .store.recents import add_recent
from .store.session import RestoredSession, RestoredTab, TabState

log = logging.getLogger("cendat_gui.tabs")

IDLE = "idle"
RUNNING = "running"
COMPLETE = "complete"
INCOMPLETE = "incomplete"
CANCELLED = "cancelled"
FAILED = "failed"
INTERRUPTED = "interrupted"
BADGES = (IDLE, RUNNING, COMPLETE, INCOMPLETE, CANCELLED, FAILED, INTERRUPTED)
BADGE_TEXT = {
    IDLE: "Idle",
    RUNNING: "Running",
    COMPLETE: "Complete",
    INCOMPLETE: "Incomplete",
    CANCELLED: "Cancelled",
    FAILED: "Failed",
    INTERRUPTED: "Interrupted",
}
_STATE_BADGE = {
    RunState.COMPLETED: COMPLETE,
    RunState.INCOMPLETE: INCOMPLETE,
    RunState.CANCELLED: CANCELLED,
    RunState.FAILED: FAILED,
}
HOME = "home"
PAGE = "page"
#: Lines of "what is missing" a result's facts keep, and places named per line.
MISSING_LINES = 4
MISSING_PLACES = 3
#: A level's places, in the plural.
PLURALS = {
    "state": "states", "county": "counties", "tract": "tracts", "block group": "block groups", "place": "places",
    "us": "the nation", "region": "regions", "division": "divisions", "county subdivision": "county subdivisions",
    "zip code tabulation area": "ZIP code areas", "public use microdata area": "PUMAs",
    "congressional district": "congressional districts",
}
#: How long a closed tab's folder waits for its run's end and archive work.
CLOSE_WAIT = 30.0
#: How long replacing or deleting a tab's archive waits for the result
#: loaded from it to be closed.
ARCHIVE_WAIT = 30.0
#: The archive's folder name under a tab's folder (the store's).
ARCHIVE = "archive"


class ArchiveOps(atomic.Ops):
    """The store's file operations, with one rule added at the step where a
    tab's archive is first touched by a swap or a delete: the folder is
    renamed aside (``archive`` to ``.archive.old-…``). By then the new
    archive is complete on disk under another name (``.archive.new-…``);
    before the rename, ``before_aside(tab_id)`` waits until the result loaded
    from the old archive has been closed (see :meth:`Tabs.before_archive_moved`).
    Every other step is the wrapped operations' own."""

    def __init__(self, base: atomic.Ops, before_aside: Any) -> None:
        self.base = base
        self.before_aside = before_aside

    def rename(self, source: Path, target: Path) -> None:
        if Path(source).name == ARCHIVE and Path(target).name.startswith(f".{ARCHIVE}.old-"):
            self.before_aside(Path(source).parent.name)
        self.base.rename(source, target)

    def open_new(self, path: Path) -> Any:
        return self.base.open_new(path)

    def write(self, handle: Any, data: bytes) -> None:
        self.base.write(handle, data)

    def sync(self, handle: Any) -> None:
        self.base.sync(handle)

    def close(self, handle: Any) -> None:
        self.base.close(handle)

    def replace(self, source: Path, target: Path) -> None:
        self.base.replace(source, target)

    def mkdir(self, path: Path) -> None:
        self.base.mkdir(path)

    def sync_dir(self, path: Path) -> None:
        self.base.sync_dir(path)

    def remove(self, path: Path) -> None:
        self.base.remove(path)

    def remove_tree(self, path: Path) -> None:
        self.base.remove_tree(path)

    def pause(self, seconds: float) -> None:
        self.base.pause(seconds)


#: What a tab says when only a key can fix what failed.
KEY_NEEDED = "This run needs a Census API key: none was given, or the Census API refused the one in use. Enter a key."
KEY_REFUSED = ("The Census API refused the key, so part of the result is missing. Enter a key; then Retry what failed "
               "fetches what is missing.")
KEY_REPLACED = "A new key is in use: Retry what failed fetches what is missing."


class NeedKey(Exception):
    """A run needs a key and none is held: the window opens the key dialog."""


# --------------------------------------------------------------------------
# Facts about a result
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ResultFacts:
    """What the window shows about the current result, read once when it
    becomes current (no engine object is kept)."""

    rows: int
    complete: bool
    missing: tuple = ()  # lines in the user's terms
    retry: str = "no"  # the result's retry eligibility: yes, after_new_key or no
    outstanding: bool = False
    columns: int = 0
    key_epoch: int = 0  # which key the app had when this result arrived


def _codes_text(codes: Any) -> str:
    codes = tuple(codes)
    shown = ", ".join(codes[:MISSING_PLACES])
    more = len(codes) - MISSING_PLACES
    return shown + (f" and {more} more" if more > 0 else "")


def places_text(level: str, path: tuple, codes: Any) -> str:
    """The places of a partition in the user's terms: "counties in state
    13", "counties 001, 003 in state 12", "tracts in county 007 in state
    44" (the first few codes, then how many more)."""
    plural = PLURALS.get(level, f"areas at the {level} level")
    head = f"{plural} {_codes_text(codes)}" if isinstance(codes, tuple) and codes else plural
    for name, code in reversed(tuple(path)):
        if isinstance(code, str):
            head += f" in {name} {code}"
        elif isinstance(code, tuple) and code:
            head += f" in {name} {_codes_text(code)}"
        else:
            head += f" in every {name}"
    return head


def missing_lines(result: Any) -> list:
    """What is missing from ``result``, one line per failure, bounded: which
    product and places, what (data, boundaries, a list of places), and why,
    in words (:func:`cendat_gui.errors.failure_text`)."""
    failures = tuple(result.failures)
    try:
        partitions = {pc.id: pc.partition for pc in result.coverage.partitions}
    except Exception:  # noqa: BLE001 - places unknown: said without them
        partitions = {}
    targets = tuple(result.query.targets)
    lines = [_failure_line(f, partitions, targets) for f in failures[:MISSING_LINES]]
    if len(failures) > MISSING_LINES:
        lines.append(f"…and {len(failures) - MISSING_LINES} more")
    return lines


def _failure_line(failure: Any, partitions: dict, targets: tuple) -> str:
    def get(name: str) -> Any:
        try:
            return failure.get(name)
        except Exception:  # noqa: BLE001 - a record without the member
            return getattr(failure, name, None)

    index = getattr(failure, "target_index", None)
    target = targets[index] if isinstance(index, int) and 0 <= index < len(targets) else None
    product = f"{target.product.dataset} {target.product.vintage}" if target is not None else "the query"
    level = target.level.name if target is not None else str(get("level") or "")
    stage = get("stage") or "data"
    what = {"geometry": "boundaries", "discovery": "the list of places", "planning": "the plan"}.get(stage, "data")
    places = []
    for pid in getattr(failure, "partition_ids", ()) or ():
        partition = partitions.get(pid)
        if partition is not None and level:
            places.append(places_text(level, partition.path, partition.codes))
    where = "; ".join(places[:MISSING_PLACES])
    if len(places) > MISSING_PLACES:
        where += f" and {len(places) - MISSING_PLACES} more groups of places"
    subject = f"{product}, {where}" if where else product
    return f"{subject}: {what} missing, because {failure_text(get('kind'))}."


def facts_of(result: Any, key_epoch: int = 0) -> ResultFacts:
    """Read the facts of a result (window's thread; cheap reads only)."""
    rows = sum(int(s.n_rows) for s in result.sets)
    complete = bool(result.complete)
    missing: list = []
    eligibility = None
    if not complete:
        missing = missing_lines(result)
        if not missing:
            missing = ["Some of what was asked for did not arrive."]
        try:
            eligibility = result.retry_eligibility()
        except Exception:  # noqa: BLE001 - no answer: no retry offered
            log.warning("retry eligibility could not be read", exc_info=True)
    try:
        columns = len(result.column_names)
    except Exception:  # noqa: BLE001
        columns = 0
    return ResultFacts(
        rows=rows,
        complete=complete,
        missing=tuple(missing),
        retry=eligibility.answer if eligibility is not None else "no",
        outstanding=bool(eligibility.outstanding) if eligibility is not None else False,
        columns=columns,
        key_epoch=key_epoch,
    )


# --------------------------------------------------------------------------
# A tab
# --------------------------------------------------------------------------


def new_tab_id() -> str:
    return "t" + secrets.token_hex(6)


class Tab:
    """One open tab (see the module docstring)."""

    def __init__(self, tab_id: str, name: str, controller_factory: Callable[["Tab"], TabController], *,
                 mode: str = "workbench", screen: str = HOME) -> None:
        self.id = tab_id
        self.name = name
        self.mode = mode
        self.screen = screen
        self.owner = Owner(f"tab {tab_id}")
        self.runlog = RunLog()
        self.badge = IDLE
        self.facts: Optional[ResultFacts] = None
        self.message: Optional[str] = None
        self.message_kind = "info"  # info, warn, bad
        self.archive: Optional[str] = None
        self.restored: Optional[RestoredTab] = None
        self.loading = False
        self.view: dict = {}
        self.closed = False
        self.first_shown = False
        #: The key count now (the context's), and the count at which a run
        #: was refused for want of a key (None: it was not).
        self.key_epoch: Callable[[], int] = lambda: 0
        self.key_error_epoch: Optional[int] = None
        self._wake_lock = threading.Lock()
        self._waker: Optional[Callable[[], None]] = None
        self._wake_pending = False
        self.controller = controller_factory(self)
        #: The query pane's model (:class:`~cendat_gui.draft.tabdraft.TabDraft`),
        #: set by :class:`Tabs`.
        self.pane: Any = None

    # -- wake-ups (any thread) -------------------------------------------------

    def request_wakeup(self) -> None:
        with self._wake_lock:
            waker = self._waker
            if waker is None:
                self._wake_pending = True
                return
        waker()

    def attach_waker(self, waker: Optional[Callable[[], None]]) -> None:
        """Where this tab's wake-ups go (the window's Wakeup for the tab).
        A wake-up asked for before is passed on now."""
        with self._wake_lock:
            self._waker = waker
            pending, self._wake_pending = self._wake_pending, False
        if pending and waker is not None:
            waker()

    # -- reading ---------------------------------------------------------------

    @property
    def query(self) -> Any:
        return self.controller.query

    @property
    def running(self) -> bool:
        return self.controller.running

    @property
    def cancelling(self) -> bool:
        return self.controller.cancelling

    @property
    def has_result(self) -> bool:
        held = self.controller.held
        return held is not None and not held.released

    @property
    def stale(self) -> bool:
        """The result on screen belongs to an earlier version of the query."""
        return self.controller.result_is_stale

    @property
    def can_retry(self) -> bool:
        """Retry can fetch what is missing: the result says trying again can
        help, or it needs a new key and one was entered since."""
        facts = self.facts
        if self.running or not self.has_result or facts is None or facts.complete or not facts.outstanding:
            return False
        return facts.retry == "yes" or (facts.retry == "after_new_key" and self.key_epoch() > facts.key_epoch)

    @property
    def needs_key(self) -> bool:
        """What failed can only be fixed by a key: the run was refused for
        want of one, or the result's retry needs a new one, and no key was
        entered since."""
        if self.running:
            return False
        if self.key_error_epoch is not None and self.key_error_epoch == self.key_epoch():
            return True
        facts = self.facts
        return (self.has_result and facts is not None and not facts.complete and facts.retry == "after_new_key"
                and self.key_epoch() == facts.key_epoch)

    @property
    def key_replaced_since(self) -> bool:
        """The result needed a new key, and one was entered since."""
        facts = self.facts
        return (facts is not None and not facts.complete and facts.retry == "after_new_key"
                and self.key_epoch() > facts.key_epoch and not self.running)

    def state(self) -> TabState:
        view = dict(self.view)
        view["screen"] = self.screen
        view["badge"] = self.badge
        selection = self.pane.selection() if self.pane is not None else None
        return TabState(id=self.id, name=self.name, mode=self.mode, selection=selection, view=view, query=self.query,
                        running=self.running, archive=self.archive)

    def __repr__(self) -> str:
        return f"Tab({self.id!r}, {self.name!r}, {self.badge})"


# --------------------------------------------------------------------------
# The tabs
# --------------------------------------------------------------------------


class Tabs:
    """The open tabs of the app's one window. ``ctx`` is the app's
    :class:`~cendat_gui.context.Context`."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.tabs: list = []
        self.active: Optional[Tab] = None
        self._listeners: list = []
        self.restored = False
        self.restore_problem: Optional[str] = None
        self._closing_jobs: list = []
        self.closed = False
        #: Per tab, the result loaded from its working archive (the only kind
        #: of result that could hold the archive's files), until it is closed.
        self._from_archive: dict = {}
        self._from_archive_lock = threading.Lock()
        #: The catalog reads of every tab's query pane (one cache).
        self.reads = Reads(ctx.jobs, lambda: ctx.engine.catalog)

    # -- what a tab's query pane is given (see cendat_gui.draft.tabdraft) ------------

    @property
    def engine(self) -> Any:
        return self.ctx.engine

    @property
    def jobs(self) -> Any:
        return self.ctx.jobs

    @property
    def run_settings(self) -> Any:
        return self.ctx.run_settings

    def use_run_settings(self, settings: Any) -> None:
        """Runs started from now on, in every open tab, use ``settings`` (the
        tries a request gets changed). A run already going keeps the
        settings it was started with: the controller hands them to the
        engine at the start, and they are not read again."""
        for tab in self.tabs:
            if not tab.controller.closed:
                tab.controller.use_settings(settings)

    def has_key(self) -> bool:
        return self.ctx.has_key()

    def key_changed(self) -> None:
        """The engine was given another key (or none): every tab's preview
        that waited for a key, or whose key was refused, is made again."""
        for tab in list(self.tabs):
            if not tab.closed and tab.pane is not None:
                tab.pane.key_changed()

    def draft_changed(self, tab: Tab, write: bool = True) -> None:
        """A tab's draft, or what is known about it, changed: the session is
        written (for an edit) and the window told."""
        if tab.closed:
            return
        if write:
            self.write_session()
        self._tell("changed", tab)

    def set_query(self, tab: Tab, query: Any) -> None:
        """The draft compiled to ``query`` (None: it no longer compiles)."""
        if tab.closed or tab.controller.closed or query == tab.controller.query:
            return
        tab.controller.edit(query)

    def edit_draft(self, tab: Tab, draft: Any, *, undo_text: Optional[str] = None) -> None:
        """The one way to edit a tab's draft (see
        :meth:`~cendat_gui.draft.tabdraft.TabDraft.edit`). Editing while a
        run is active is allowed: the result on screen then belongs to the
        earlier query."""
        self._check_tab(tab)
        tab.pane.edit(draft, undo_text=undo_text)

    def _load(self, tab: Tab, query: Any) -> None:
        """A query from a sample, a file or the recent list: the controller
        holds it as given, the pane its draft (or the query read-only).
        No query: a new one, begun with the settings' default for margins
        of error and annotations."""
        tab.pane.load_query(query)
        if query is not None and query != tab.controller.query:
            tab.controller.edit(query)
        if query is None and self.ctx.settings.attributes and not tab.pane.draft.options.attributes:
            draft = tab.pane.draft
            tab.pane.edit(dataclasses.replace(draft, options=dataclasses.replace(draft.options, attributes=True)))

    # -- listeners ---------------------------------------------------------------

    def listen(self, listener: Callable[[str, Optional[Tab]], Any]) -> None:
        """``listener(event, tab)``: ``opened``, ``closed``, ``changed``,
        ``activated``, ``restored``, ``recents``."""
        self._listeners.append(listener)

    def _tell(self, event: str, tab: Optional[Tab]) -> None:
        for listener in list(self._listeners):
            listener(event, tab)

    # -- making tabs ------------------------------------------------------------------

    def _controller_for(self, tab: Tab) -> TabController:
        ctx = self.ctx
        session = ctx.session

        def writer(result: Any, _folder: Any) -> str:
            return session.save_archive(tab.id, result, name=tab.name, mode=tab.mode)

        return TabController(ctx.engine, tab.request_wakeup, settings=ctx.run_settings, archive_writer=writer,
                             executor=ctx.jobs.execute)

    def _make(self, tab_id: str, name: str, *, screen: str = HOME, mode: str = "workbench") -> Tab:
        tab = Tab(tab_id, name, self._controller_for, mode=mode, screen=screen)
        tab.key_epoch = lambda: self.ctx.key_epoch
        tab.pane = TabDraft(tab, self)
        return tab

    def open(self, query: Any = None, name: Optional[str] = None, *, activate: bool = True) -> Tab:
        """A new tab: its home screen, or its page with ``query``."""
        self._check_open()
        tab = self._make(new_tab_id(), name or "New tab", screen=PAGE if query is not None else HOME)
        if query is not None:
            self._load(tab, query)
        self.tabs.append(tab)
        if activate or self.active is None:
            self.active = tab
        self.write_session()
        self._tell("opened", tab)
        if activate:
            self._tell("activated", tab)
        return tab

    def choose(self, tab: Tab, query: Any, name: Optional[str] = None) -> None:
        """Show ``tab``'s page with ``query`` (from the home screen)."""
        self._check_tab(tab)
        if tab.running:
            raise ControllerError("A run is active in this tab: cancel it first.")
        self._load(tab, query)
        tab.screen = PAGE
        if name:
            tab.name = name
        tab.message = None
        self.write_session()
        self._tell("changed", tab)

    def rename(self, tab: Tab, name: str) -> None:
        self._check_tab(tab)
        tab.name = name
        self.write_session()
        self._tell("changed", tab)

    def activate(self, tab: Tab) -> None:
        self._check_tab(tab)
        if self.active is tab:
            return
        self.active = tab
        self.write_session()
        self._tell("activated", tab)

    def find(self, tab_id: str) -> Optional[Tab]:
        return next((t for t in self.tabs if t.id == tab_id), None)

    # -- runs -------------------------------------------------------------------------

    def run(self, tab: Tab) -> bool:
        """Start ``tab``'s run (the engine is asked on the pool; the tab runs
        at once). ``NeedKey`` when no key is held; False, with the tab's
        message set, when the tab cannot run now. A refusal by the engine
        arrives through the drain: the tab ends failed with the reason."""
        self._check_tab(tab)
        why = tab.pane.cannot_run() if tab.pane is not None else None
        if why:
            tab.pane.asked = True
            self._say(tab, f"This query cannot run yet: {why.rstrip('.')}.", "warn")
            return False
        if not self.ctx.has_key():
            tab.key_error_epoch = self.ctx.key_epoch
            self._say(tab, KEY_NEEDED, "bad")
            raise NeedKey()
        try:
            tab.controller.start()
        except CendatError as exc:
            if needs_key(exc):
                raise NeedKey() from None
            self._say(tab, describe(exc), "bad")
            return False
        except ControllerError as exc:
            self._say(tab, str(exc), "warn")
            return False
        tab.runlog.clear()
        tab.badge = RUNNING
        tab.message = None
        tab.key_error_epoch = None
        self.write_session()
        self._remember(tab.query)
        self._tell("changed", tab)
        return True

    def retry(self, tab: Tab) -> bool:
        """Retry what the tab's result left unresolved."""
        self._check_tab(tab)
        if not tab.can_retry:
            return False
        try:
            tab.controller.retry()
        except (CendatError, ControllerError) as exc:
            self._say(tab, describe(exc), "bad")
            return False
        tab.runlog.clear()
        tab.badge = RUNNING
        tab.message = None
        self.write_session()
        self._tell("changed", tab)
        return True

    def cancel(self, tab: Tab) -> None:
        self._check_tab(tab)
        tab.controller.cancel()
        self._tell("changed", tab)

    def cancel_all(self) -> list:
        """Cancel every running tab; the tabs that were running."""
        running = [t for t in self.tabs if t.running]
        for tab in running:
            tab.controller.cancel()
            self._tell("changed", tab)
        return running

    def running_tabs(self) -> list:
        return [t for t in self.tabs if t.running]

    def busy(self) -> bool:
        """Some tab runs, or saves its archive."""
        return any(t.running or t.controller.jobs() for t in self.tabs)

    def _say(self, tab: Tab, text: str, kind: str = "info") -> None:
        tab.message = text
        tab.message_kind = kind
        self._tell("changed", tab)

    def _remember(self, query: Any) -> None:
        ctx = self.ctx
        if query is None:
            return
        now = datetime.now(timezone.utc)

        def work(_token: Any) -> Any:
            return add_recent(ctx.layout.recents_file, query, now, ctx.guard)

        ctx.jobs.submit("recents", work, self._on_recents)

    def _on_recents(self, outcome: Outcome) -> None:
        if outcome.error is not None:
            log.warning("the recent queries could not be written: %s", describe(outcome.error))
        self._tell("recents", None)

    # -- the drain --------------------------------------------------------------------

    def drain(self, tab: Tab) -> Any:
        """Apply what arrived for ``tab`` (its wake-up): the controller's
        update, then what it means for the tab. Returns the update."""
        if tab.closed:
            return None
        update = tab.controller.drain()
        changed = bool(update.progress or update.events or update.jobs or update.ended is not None or update.dropped)
        tab.runlog.feed(update)
        for job in update.jobs:
            if job.name == "archive":
                self._archive_saved(tab, job)
        if update.ended is not None:
            self._ended(tab, update)
        if changed:
            self._tell("changed", tab)
        return update

    def _ended(self, tab: Tab, update: Any) -> None:
        state = update.ended
        tab.badge = _STATE_BADGE.get(state, FAILED)
        if update.published:
            held = tab.controller.held
            tab.facts = (facts_of(held.result, self.ctx.key_epoch)
                         if held is not None and held.result is not None else None)
            if tab.facts is not None and not tab.facts.complete and state == RunState.COMPLETED:
                tab.badge = INCOMPLETE
            self._save_archive(tab)
        if update.error is not None:
            text = describe(update.error)
            if needs_key(update.error):
                text = KEY_NEEDED
                tab.key_error_epoch = self.ctx.key_epoch
            self._say(tab, text, "bad")
        elif state == RunState.CANCELLED:
            self._say(tab, "Cancelled. What arrived is kept, and is saved with the tab.", "warn")
        self.write_session()

    def _save_archive(self, tab: Tab) -> None:
        try:
            tab.controller.save_archive(self.ctx.session.tab_folder(tab.id))
        except ControllerError:
            pass  # the result went meanwhile (the tab closed)

    def _archive_saved(self, tab: Tab, job: Any) -> None:
        if job.error is not None:
            text = describe(job.error)
            self._say(tab, f"The results could not be kept for the next start: {text}", "warn")
            return
        if job.cancelled:
            return
        tab.archive = job.value
        tab.restored = None
        self.write_session()

    # -- restore and lazy loading ---------------------------------------------------

    def restore(self, on_done: Optional[Callable[[], Any]] = None) -> Any:
        """Read the session as a job; the tabs appear when it is done. Every
        tab of the last session comes back, with its result loaded lazily,
        whatever the settings say; when they say a new tab opens at start
        (``open_at_start`` is ``home``), a new tab is put in front of them:
        an untouched, empty one the session holds already, else a new one
        (so empty tabs do not pile up from start to start). Nothing is
        removed either way."""
        session = self.ctx.session
        fresh = self.ctx.settings.open_at_start == "home"

        def work(_token: Any) -> RestoredSession:
            return session.restore()

        def done(outcome: Outcome) -> None:
            self.restored = True
            if outcome.error is not None:
                self.restore_problem = describe(outcome.error)
                log.warning("the session could not be restored: %s", self.restore_problem)
            elif outcome.value is not None and not self.closed:
                self._apply_restore(outcome.value)
            if fresh and not self.closed:
                # In front: an untouched, empty tab the session already
                # holds, or a new one; the restored tabs stay behind it.
                empty = next((t for t in reversed(self.tabs) if self._untouched(t)), None)
                if empty is None:
                    self.open()
                else:
                    self.activate(empty)
            self._tell("restored", None)
            if on_done is not None:
                on_done()

        return self.ctx.jobs.submit("restore", work, done)

    @staticmethod
    def _untouched(tab: Tab) -> bool:
        """Nothing in the tab: no query, no draft content, no result kept
        or held, not running."""
        pane = tab.pane
        return (tab.query is None and not tab.running and not tab.has_result and tab.restored is None
                and tab.archive is None and pane is not None and pane.fixed is None and pane.draft.empty)

    def _apply_restore(self, restored: RestoredSession) -> None:
        self.restore_problem = restored.problem
        for line in restored.recovered:
            log.info("session recovery: %s", line)
        for rt in restored.tabs:
            state = rt.state
            view = dict(state.view or {})
            screen = view.pop("screen", PAGE if state.query is not None else HOME)
            badge = view.pop("badge", IDLE)
            tab = self._make(state.id, state.name, screen=screen if screen in (HOME, PAGE) else HOME, mode=state.mode)
            tab.view = view
            if state.query is not None:
                tab.controller.edit(state.query)
            tab.pane.restore(state.selection, state.query)
            tab.archive = state.archive
            tab.badge = badge if badge in BADGES and badge != RUNNING else IDLE
            if rt.interrupted:
                tab.badge = INTERRUPTED
                tab.message, tab.message_kind = "The app stopped while this tab was running. Run it again.", "warn"
            if rt.archive_path is not None:
                tab.restored = rt
            elif rt.problem:
                tab.message, tab.message_kind = rt.problem, "warn"
                tab.archive = None
                if tab.badge != INTERRUPTED:
                    tab.badge = IDLE
            self.tabs.append(tab)
            self._tell("opened", tab)
        if self.tabs:
            self.active = self.find(restored.active) if restored.active else None
            self.active = self.active or self.tabs[0]
            self._tell("activated", self.active)
        self.write_session()

    def ensure_loaded(self, tab: Tab) -> bool:
        """Load a restored tab's result if it is not loaded (the tab is
        shown). Returns whether a load was started."""
        if tab.closed or tab.loading or tab.restored is None or tab.restored.archive_path is None:
            return False
        if tab.has_result or tab.running:
            return False
        restored = tab.restored
        session = self.ctx.session
        tab.loading = True

        def work(_token: Any) -> tuple:
            return session.open_result(restored)

        def done(outcome: Outcome) -> None:
            tab.loading = False
            if outcome.error is not None:
                tab.restored = None
                self._say(tab, f"The results kept for this tab could not be read ({describe(outcome.error)}). "
                               "Run the query again.", "warn")
                return
            result, reason = outcome.value
            if result is None:
                tab.restored = None
                tab.archive = None
                if tab.badge != INTERRUPTED:
                    tab.badge = IDLE
                self._say(tab, reason or "The results kept for this tab could not be read. Run the query again.", "warn")
                self.write_session()
                return
            if tab.closed or tab.running:
                self._dispose(result)
                return
            tab.controller.adopt(result, tab.controller.revision)
            with self._from_archive_lock:
                self._from_archive[tab.id] = result
            tab.restored = None
            tab.facts = facts_of(result, self.ctx.key_epoch)
            if tab.badge in (IDLE, COMPLETE) and not tab.facts.complete:
                tab.badge = INCOMPLETE
            self._tell("changed", tab)

        def drop(value: Any) -> None:
            _close(value[0] if isinstance(value, tuple) else value)

        self.ctx.jobs.submit("load", work, done, owner=tab.owner, on_drop=drop)
        return True

    def before_archive_moved(self, tab_id: str) -> None:
        """Called on a worker by the store's operations (:class:`ArchiveOps`)
        just before ``tab_id``'s archive folder is renamed aside to be
        replaced or deleted, the new archive (if any) being complete on disk
        under another name.

        The engine's loader would read the rows of a large archive from its
        files, which then stay open; and the result of a retry, which shares
        its parent's rows, would keep them open past the parent's close,
        while its own archive takes the old one's place (on Windows a folder
        with an open file cannot be moved). So the store asks for the rows in
        memory (``load_result(from_disk=False)``): a result loaded from an
        archive holds none of its files open. The order is kept all the
        same, so that it holds for any loader: the old result has been
        unpublished (a new result replaced it, or the tab closed), its
        readers have let go of it (the table moves to the new result first),
        and it is closed on the pool; only then is its folder moved. If it is
        not closed within :data:`ARCHIVE_WAIT`, the swap is refused
        (``FileBusy``): the old archive stays whole, the session keeps
        naming it, and the tab says its results could not be kept."""
        with self._from_archive_lock:
            result = self._from_archive.get(tab_id)
        if result is None:
            return
        deadline = time.monotonic() + ARCHIVE_WAIT
        while not result.closed:
            if time.monotonic() >= deadline:
                raise atomic.FileBusy("The results loaded from this tab's archive are still in use, so the archive was "
                                      "not replaced; the previous version is unchanged.", code="busy")
            time.sleep(0.01)
        with self._from_archive_lock:
            if self._from_archive.get(tab_id) is result:
                del self._from_archive[tab_id]

    def _dispose(self, result: Any) -> None:
        """Close a result nobody will show, on the pool (its cost grows with
        the result)."""
        try:
            self.ctx.jobs.execute("dispose", lambda: _close(result), lambda: _close(result))
        except RuntimeError:  # the pool is closed: close it here rather than leak it
            _close(result)

    # -- closing -------------------------------------------------------------------------

    def close(self, tab: Tab) -> Any:
        """Close ``tab`` (the window has asked, if it was running): it leaves
        the session at once; its run is cancelled; its folder is deleted
        once the run has ended and its archive work is done, off the
        window's thread. Returns the job that deletes the folder."""
        self._check_tab(tab)
        index = self.tabs.index(tab)
        self.tabs.remove(tab)
        tab.closed = True
        run = tab.controller.run
        # The folder goes only once nothing of the tab still reads or writes
        # it: its run, its controller's jobs (an archive save), and its own
        # jobs (a result being loaded).
        pending = [j.done for j in tab.controller.jobs()] + [h.done for h in tab.owner.handles()]
        tab.pane.close()
        tab.owner.close()
        tab.controller.close()
        tab.attach_waker(None)
        if self.active is tab:
            self.active = self.tabs[min(index, len(self.tabs) - 1)] if self.tabs else None
        self.write_session()
        session = self.ctx.session

        def work(token: Any) -> None:
            if run is not None:
                run.wait(CLOSE_WAIT)
            for done in pending:
                done.wait(CLOSE_WAIT)
            self.before_archive_moved(tab.id)  # the folder goes once nothing loaded from it is open
            session.drop_tab(tab.id)

        job = self.ctx.jobs.submit("close tab", work, self._on_closed)
        self._closing_jobs.append(job)
        self._tell("closed", tab)
        if self.active is not None:
            self._tell("activated", self.active)
        return job

    def _on_closed(self, outcome: Outcome) -> None:
        if outcome.error is not None:
            log.warning("a closed tab's folder could not be deleted: %s", describe(outcome.error))

    # -- the session --------------------------------------------------------------------

    def states(self) -> list:
        return [t.state() for t in self.tabs]

    def write_session(self) -> None:
        """Write the session as the tabs are now (off this thread, newest
        state wins). Never before the session on disk has been restored:
        until then the file holds the last session's tabs, and writing what
        this process has (perhaps nothing yet) would lose them. The restore
        writes the session itself once it has merged them in."""
        if self.closed or not self.restored:
            return
        try:
            self.ctx.session_writer.submit(self.states(), self.active.id if self.active else None)
        except (RuntimeError, ValueError, StoreError) as exc:
            log.warning("the session could not be written: %s", exc)

    def shutdown(self) -> None:
        """At exit: write the session as it is (a tab still running is kept
        as running, and comes back interrupted), then close every tab's
        controller without deleting anything. Safe twice."""
        if self.closed:
            return
        self.write_session()
        self.closed = True
        self.reads.close()
        for tab in self.tabs:
            tab.owner.close()
            tab.controller.close()
            tab.attach_waker(None)

    # -- checks -----------------------------------------------------------------------------

    def _check_open(self) -> None:
        if self.closed:
            raise ControllerError("The app is closing.")

    def _check_tab(self, tab: Tab) -> None:
        self._check_open()
        if tab.closed or tab not in self.tabs:
            raise ControllerError("The tab is closed.")


def _close(result: Any) -> None:
    if result is None:
        return
    try:
        result.close()
    except Exception:  # noqa: BLE001
        pass


__all__ = ["BADGES", "BADGE_TEXT", "NeedKey", "ResultFacts", "Tab", "Tabs", "facts_of"]
