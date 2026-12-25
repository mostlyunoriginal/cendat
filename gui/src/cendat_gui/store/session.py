"""The session: ``session.json`` and ``session/<tab>/``. No Qt imports.

``session.json`` holds, for each open tab, its name, mode, selection (as the
app holds it, valid or not), recipe and view state, the query it last ran
(if any), whether a run was in flight, and the digest of the query its
working archive belongs to::

    {"schema": 1, "saved_at": "...Z", "active": "t1",
     "tabs": [{"id": "t1", "name": "...", "mode": "guided" | "workbench",
               "selection": {...} | null, "recipe": {...} | null,
               "view": {...}, "query": {...} | null, "running": false,
               "archive": "sha256:..." | null}, ...]}

A tab's working archive is ``session/<tab>/archive``, the engine's own
result archive. It is written by :meth:`SessionStore.save_archive`, which
builds the new one beside the old and replaces it only once it is complete
on disk (:func:`~.atomic.replace_folder`); the session file is written
after it (:meth:`SessionStore.write`, on every change of tab state), and
names the digest of the query the archive belongs to, so the two can never
be mistaken for each other's.

**Restoring** (:meth:`SessionStore.restore`) first finishes or undoes what
a crash interrupted (temporary files and folders), then reads
``session.json`` as a file from a stranger; only once it has been read are
the folders of tabs it does not list (closed tabs) deleted. A missing or
damaged session file deletes nothing: one tab is rebuilt from each readable
working archive, whose app files (the query file, the recipe and
``tab.json``) describe it. Each tab comes back as a :class:`RestoredTab`. Its archive is
looked at cheaply (the engine's ``archive_info``: the manifest parses, the
files are those listed with their lengths, the query is the one named) and
loaded only when the tab is first shown (:meth:`SessionStore.open_result`,
the engine's full ``load_result``). An archive that fails either check is
not returned: the tab keeps its query and gets a reason. A tab whose run
was in flight comes back ``interrupted``.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cendat.contracts import Query, QueryError, QueryFileError
from cendat.contracts import errors as E
from cendat.engine import archive_info, load_result, read_app_files

from . import atomic
from .guard import KeyGuard
from .jsonfile import Fields, StoreError, check_schema, encode, iso, parse, read_document
from .querydoc import MAX_APP_BYTES, issue_of, read_result_recipe, result_app_files

SCHEMA = 1
MODES = ("guided", "workbench")
MAX_TABS = 200
MAX_NAME = 200
MAX_SELECTION_BYTES = 5_000_000
MAX_QUERY_BYTES = 5_000_000
MAX_VIEW_BYTES = 64 * 1024
MAX_BYTES = 64 * 1024 * 1024
TAB_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
ARCHIVE = "archive"
TAB_FILE = "tab.json"
TAB_FILE_SCHEMA = 1
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class TabState:
    """What the window holds of one tab, as the session keeps it."""

    id: str
    name: str
    mode: str = "workbench"
    selection: dict | None = None
    recipe: dict | None = None
    view: dict = field(default_factory=dict)
    query: Query | None = None
    running: bool = False
    archive: str | None = None  # the digest of the query the working archive belongs to

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not TAB_ID.fullmatch(self.id):
            raise ValueError("a tab id is 1 to 32 lower-case letters, digits and '-'")
        if not isinstance(self.name, str) or len(self.name) > MAX_NAME:
            raise ValueError(f"a tab name is text of at most {MAX_NAME} characters")
        if self.mode not in MODES:
            raise ValueError(f"a tab's mode is one of {MODES}")
        if self.archive is not None and not (isinstance(self.archive, str) and _DIGEST.fullmatch(self.archive)):
            raise ValueError("a tab's archive is named by a query digest")
        if self.query is not None and not isinstance(self.query, Query):
            raise TypeError("a tab's query is a Query")

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "mode": self.mode,
            "selection": self.selection,
            "recipe": self.recipe,
            "view": self.view,
            "query": None if self.query is None else self.query.to_json(),
            "running": self.running,
            "archive": self.archive,
        }


@dataclass(frozen=True)
class RestoredTab:
    """A tab as it comes back at launch.

    ``archive_path`` is set when the tab has a working archive that passed
    the cheap check; :meth:`SessionStore.open_result` loads it. ``problem``
    says why results are not there when they should be; ``interrupted`` that
    a run was in flight when the app stopped."""

    state: TabState
    archive_path: Path | None = None
    interrupted: bool = False
    problem: str | None = None
    recovered: bool = False  # rebuilt from the archive's own files, not the session file's


@dataclass(frozen=True)
class RestoredSession:
    tabs: tuple[RestoredTab, ...] = ()
    active: str | None = None
    problem: str | None = None  # why the session file itself was not used
    recovered: tuple[str, ...] = ()  # what recovery did, for a log
    unreadable: tuple[str, ...] = ()  # tab folders that could not be rebuilt


class SessionStore:
    def __init__(self, root: Any, guard: KeyGuard, *, ops: atomic.Ops | None = None) -> None:
        self.root = Path(root)
        self.file = self.root / "session.json"
        self.folder = self.root / "session"
        self.guard = guard
        self.ops = ops

    # ------------------------------------------------------------ writing

    def tab_folder(self, tab_id: str) -> Path:
        if not isinstance(tab_id, str) or not TAB_ID.fullmatch(tab_id):
            raise ValueError("not a tab id")
        return self.folder / tab_id

    def encode(self, tabs: Sequence[TabState], active: str | None = None) -> bytes:
        if len(tabs) > MAX_TABS:
            raise StoreError(f"The session keeps at most {MAX_TABS} tabs.", code="too_large")
        ids = [t.id for t in tabs]
        if len(set(ids)) != len(ids):
            raise ValueError("two tabs have the same id")
        if active is not None and active not in ids:
            raise ValueError("the active tab is not one of the tabs")
        document = {
            "schema": SCHEMA,
            "saved_at": iso(datetime.now(timezone.utc)),
            "active": active,
            "tabs": [t.to_json() for t in tabs],
        }
        data = encode(document)
        if len(data) > MAX_BYTES:
            raise StoreError("The session is larger than the app keeps.", code="too_large")
        # A precise message first (which tab, which field), then the file as written.
        for t in tabs:
            for what, value in (("tab name", t.name), ("tab's selection", t.selection), ("recipe", t.recipe),
                                ("tab's view state", t.view)):
                if value is not None:
                    self.guard.check(value, what, self.file)
        self.guard.check(data, "session", self.file)
        return data

    def write(self, tabs: Sequence[TabState], active: str | None = None) -> None:
        """Write ``session.json`` (atomically) for these tabs. Call on every
        change of tab state, after any :meth:`save_archive`."""
        self.root.mkdir(parents=True, exist_ok=True)
        atomic.write_file(self.file, self.encode(tabs, active), what="session file", ops=self.ops)

    def save_archive(self, tab_id: str, result: Any, *, name: str = "", mode: str = "workbench",
                     recipe: dict | None = None) -> str:
        """Save ``result`` as the tab's working archive, replacing the old one
        only once the new one is complete on disk. Returns the digest of
        its query, for the tab's ``archive``; then write the session.

        The archive describes itself, as a saved result does: its app files
        are the query file (with ``recipe``), the recipe, and ``tab.json``
        (the tab's name and mode), so a lost session file can be rebuilt
        from the archives (:meth:`restore`)."""
        folder = self.tab_folder(tab_id)
        if mode not in MODES or not isinstance(name, str) or len(name) > MAX_NAME:
            raise ValueError("a tab's name is text of at most 200 characters and its mode one of " + ", ".join(MODES))
        self.guard.check(name, "tab name", folder)
        tab_file = encode({"schema": TAB_FILE_SCHEMA, "name": name, "mode": mode})
        files = result_app_files(result.query, recipe, self.guard, extra={TAB_FILE: tab_file})
        folder.mkdir(parents=True, exist_ok=True)
        digest = result.query.digest()

        def fill(tmp: Path) -> None:
            try:
                result.save(tmp, app_files=files)
            except (QueryError, QueryFileError) as exc:
                raise StoreError(f"The tab's results could not be kept: {issue_of(exc)[1]}", path=folder, code="write") from None

        atomic.replace_folder(folder / ARCHIVE, fill, what="tab's results", ops=self.ops)
        return digest

    def drop_archive(self, tab_id: str) -> None:
        atomic.remove_folder(self.tab_folder(tab_id) / ARCHIVE, ops=self.ops)

    def drop_tab(self, tab_id: str) -> None:
        """Delete a closed tab's folder (after the session was written
        without it; a crash between the two is cleaned up at restore)."""
        atomic.remove_folder(self.tab_folder(tab_id), ops=self.ops)

    def working_bytes(self) -> int:
        """What the working archives take on disk ("open tabs: 212 MB")."""
        total = 0
        for here, _dirs, files in os.walk(self.folder):
            for name in files:
                try:
                    total += os.lstat(os.path.join(here, name)).st_size
                except OSError:
                    pass
        return total

    # ------------------------------------------------------------ reading

    def restore(self) -> RestoredSession:
        """The session as it was written last (see the module docstring).

        Nothing under ``session/`` is deleted unless the session file was
        read successfully. When it is missing or damaged, one tab is rebuilt
        from each readable working archive (``recovered``), and what could
        not be read is listed in ``unreadable``; when it is from a newer
        version of the app, nothing is touched and no tab is returned."""
        recovered = list(atomic.recover(self.file, ops=self.ops))
        problem = None
        try:
            document = read_document(self.file, limit=MAX_BYTES, what="session file")
            if document is None:
                raise StoreError("There was no session file.", path=self.file, code="missing")
            tabs, active = _read(document, self.file)
        except StoreError as exc:
            if exc.code == "newer_schema":
                return RestoredSession(problem=exc.message, recovered=tuple(recovered))
            problem = exc.message
            tabs = None
        if tabs is None:
            rebuilt, unreadable = self._rebuild(recovered)
            if not rebuilt and not unreadable and problem and "no session file" in problem:
                problem = None  # a first start: nothing to say
            return RestoredSession(tuple(rebuilt), rebuilt[0].state.id if rebuilt else None, problem, tuple(recovered),
                                   tuple(unreadable))
        keep = {t.id for t in tabs}
        if self.folder.is_dir():
            for name in sorted(os.listdir(self.folder)):
                path = self.folder / name
                if name in keep:
                    recovered.extend(atomic.recover(path / ARCHIVE, ops=self.ops))
                else:
                    # The folder of a tab no longer in the session (a tab is
                    # in the session file from the moment it is opened, so
                    # an unlisted folder is a closed tab's), or one set aside
                    # while it was deleted: session/ is the app's own.
                    try:
                        (self.ops or atomic.DEFAULT_OPS).remove_tree(path)
                        recovered.append(f"removed closed tab {name}")
                    except OSError:
                        pass
        return RestoredSession(tuple(self._restore_tab(t) for t in tabs), active, None, tuple(recovered))

    def _rebuild(self, recovered: list) -> tuple[list[RestoredTab], list[str]]:
        """One tab per readable working archive, from the archive's own app
        files; deletes nothing."""
        rebuilt: list[tuple[Any, RestoredTab]] = []
        unreadable: list[str] = []
        try:
            names = sorted(os.listdir(self.folder))
        except OSError:
            names = []
        for name in names:
            if not TAB_ID.fullmatch(name) or not (self.folder / name).is_dir():
                continue
            path = self.folder / name / ARCHIVE
            try:
                recovered.extend(atomic.recover(path, ops=self.ops))
            except StoreError as exc:
                unreadable.append(f"Tab folder {name}: {exc.message}")
                continue
            if not path.is_dir():
                continue  # a tab that had no results: nothing to rebuild it from
            info, problem = _info(path)
            if problem is not None:
                unreadable.append(f"Tab folder {name}: {problem}")
                continue
            tab_name, mode, recipe = _tab_files(path)
            state = TabState(id=name, name=tab_name or "Recovered tab", mode=mode, recipe=recipe,
                             query=info.query, archive=info.query.digest())
            rebuilt.append((info.created_at, RestoredTab(state, path, recovered=True)))
        rebuilt.sort(key=lambda pair: pair[0])
        return [tab for _, tab in rebuilt], unreadable

    def _restore_tab(self, state: TabState) -> RestoredTab:
        interrupted = state.running
        path = self.tab_folder(state.id) / ARCHIVE
        if state.archive is None and not path.is_dir():
            return RestoredTab(state, None, interrupted)
        info, problem = _info(path)
        if problem is not None:
            return RestoredTab(state, None, interrupted, problem)
        digest = info.query.digest()
        if digest != state.archive:
            # The archive was written and the session file not yet (the app
            # stopped between the two): the archive describes itself, so the
            # tab takes the results of its last finished run.
            state = replace(state, query=info.query, archive=digest, running=False)
            return RestoredTab(state, path, False, None, recovered=True)
        return RestoredTab(state, path, interrupted)

    def open_result(self, tab: RestoredTab) -> tuple[Any, str | None]:
        """Load a restored tab's working archive in full (the engine checks
        every file), into memory whatever its size: the result holds none of
        the archive's files open, so the folder can be replaced or deleted
        while it, or a retry that shares its rows, is still shown.
        ``(result, None)``, or ``(None, reason)``."""
        if tab.archive_path is None:
            return None, tab.problem
        try:
            result = load_result(tab.archive_path, from_disk=False)
        except QueryFileError as exc:
            return None, _archive_problem(exc)
        except OSError as exc:
            return None, f"The results kept for this tab could not be read ({type(exc).__name__}). Run the query again."
        if result.query.digest() != tab.state.archive:
            result.close()
            return None, "The results kept for this tab belong to another query. Run the query again."
        return result, None


def _archive_problem(exc: QueryFileError) -> str:
    """Why a tab's working archive was not used, told apart by the engine's
    refusal code."""
    code, message = issue_of(exc)
    if code == E.FILE_NEWER_SCHEMA:
        return "The results kept for this tab were saved by a newer version of cendat. Update the app, or run the query again."
    if code == E.FILE_NOT_FOUND:
        return "The results kept for this tab are missing. Run the query again."
    if code == E.QUERY_TOO_LARGE:
        return f"The results kept for this tab are larger than this version reads ({message}). Run the query again."
    return f"The results kept for this tab could not be read ({message}). Run the query again."


def _info(path: Path) -> tuple[Any, str | None]:
    """The engine's cheap look at a working archive, or the reason it fails."""
    unreadable = "The results kept for this tab could not be read"
    if not path.is_dir():
        return None, f"{unreadable}: they are missing. Run the query again."
    try:
        info = archive_info(path)
    except QueryFileError as exc:
        return None, _archive_problem(exc)
    except OSError as exc:
        return None, f"{unreadable} ({type(exc).__name__}). Run the query again."
    if not info.inventory_matches:
        return None, f"{unreadable}: files are missing or damaged. Run the query again."
    return info, None


def _tab_files(path: Path) -> tuple[str, str, dict | None]:
    """The name, mode and recipe a working archive keeps; what cannot be
    read takes its default."""
    name, mode = "", "workbench"
    recipe, _problem = read_result_recipe(path)
    try:
        data = read_app_files(path).get(TAB_FILE)
        if data is not None and len(data) <= 4096:
            f = Fields(parse(data, what="tab file"), "the tab file")
            name = f.text("name", max_chars=MAX_NAME, default="")
            mode = f.choice("mode", MODES, default="workbench")
    except (StoreError, QueryFileError):
        pass
    return name, mode, recipe


def _read(document: dict, path: Path) -> tuple[list[TabState], str | None]:
    document = check_schema(document, current=SCHEMA, what="session file", path=path)
    f = Fields(document, "the session file", path)
    raw_tabs = f.items("tabs", max_items=MAX_TABS)
    tabs = [_read_tab(value, i, path) for i, value in enumerate(raw_tabs)]
    ids = [t.id for t in tabs]
    if len(set(ids)) != len(ids):
        raise StoreError("Two tabs in the session file have the same id; the file is damaged.", path=path)
    active = f.text("active", max_chars=32, default=None)
    if active not in ids:
        active = ids[0] if ids else None
    return tabs, active


def _read_tab(value: Any, i: int, path: Path) -> TabState:
    f = Fields(value, f"tab {i + 1} of the session file", path)
    tab_id = f.custom("id", _tab_id, "1 to 32 lower-case letters, digits and '-'")
    raw_query = f.json_object("query", max_bytes=MAX_QUERY_BYTES, default=None)
    query = None
    if raw_query is not None:
        try:
            query = Query.from_json(raw_query)
        except QueryError:
            raise StoreError(f"Tab {i + 1} of the session file holds a query the app cannot read; the file is damaged.",
                             path=path) from None
    return TabState(
        id=tab_id,
        name=f.text("name", max_chars=MAX_NAME),
        mode=f.choice("mode", MODES),
        selection=f.json_object("selection", max_bytes=MAX_SELECTION_BYTES, default=None),
        recipe=f.json_object("recipe", max_bytes=MAX_APP_BYTES, default=None),
        view=f.json_object("view", max_bytes=MAX_VIEW_BYTES, default={}),
        query=query,
        running=f.boolean("running", default=False),
        archive=f.custom("archive", _digest, "a query digest or null", default=None),
    )


def _tab_id(value: Any) -> str:
    if not isinstance(value, str) or not TAB_ID.fullmatch(value):
        raise ValueError
    return value


def _digest(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError
    return value


class SessionWriter:
    """Writes the session off the caller's thread, latest state only.

    :meth:`submit` (from the window's thread, on every change of tab state)
    keeps the newest snapshot and returns at once; one daemon thread writes
    it. Snapshots submitted while a write is under way are coalesced: only
    the newest is written next, so a burst of changes costs one or two
    writes, never a queue. A failed write is handed to ``on_error`` (from
    the writer's thread) and the next submit tries again. :meth:`flush`
    waits until what was submitted is on disk (at quit), within a time
    limit."""

    def __init__(self, store: SessionStore, on_error: Any = None) -> None:
        self._store = store
        self._on_error = on_error
        self._cond = threading.Condition()
        self._pending: tuple | None = None
        self._submitted = 0
        self._written = 0
        self._closed = False
        self.last_error: StoreError | None = None
        self._thread = threading.Thread(target=self._run, name="cendat-session-writer", daemon=True)
        self._thread.start()

    def submit(self, tabs: Sequence[TabState], active: str | None = None) -> None:
        snapshot = (tuple(tabs), active)
        with self._cond:
            if self._closed:
                raise RuntimeError("the session writer is closed")
            self._pending = snapshot
            self._submitted += 1
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                while self._pending is None and not self._closed:
                    self._cond.wait()
                if self._pending is None:
                    return
                (tabs, active), self._pending = self._pending, None
                target = self._submitted
            try:
                self._store.write(tabs, active)
                error = None
            except (StoreError, ValueError) as exc:
                error = exc if isinstance(exc, StoreError) else StoreError(str(exc))
            with self._cond:
                self.last_error = error
                self._written = max(self._written, target)
                self._cond.notify_all()
            if error is not None and self._on_error is not None:
                try:
                    self._on_error(error)
                except Exception:  # noqa: BLE001, S110 - the writer keeps going
                    pass

    def flush(self, timeout: float | None = None) -> bool:
        """True once everything submitted so far was written (or failed and
        was reported); False if the time limit passed first."""
        with self._cond:
            target = self._submitted
            return self._cond.wait_for(lambda: self._written >= target, timeout)

    def close(self, timeout: float | None = None) -> bool:
        """Write what is pending, then stop the thread."""
        done = self.flush(timeout)
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        return done
