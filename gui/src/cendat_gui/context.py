"""The app's one context. No Qt here.

A :class:`Context` is made once at start and closed at exit. It holds what
the window, its tabs and its dialogs share, and nothing reaches for a
global instead:

* the **engine** (one for the app: every tab's run shares its limit on
  requests in flight, which the footer shows with the count in flight now:
  :meth:`Context.requests_in_flight`) and the run settings taken from the
  app's settings;
* the **store**: the data directory's layout, the settings, the session
  and its writer, the library, the recent queries, and the key guard;
* the **key provider**, the only code that touches the stored key;
* the **job runner**, the app's one pool for work that can block;
* the **log**, key-guarded;
* the **tabs** (:class:`~cendat_gui.tabs.Tabs`);
* what the home screen offers as samples.

:meth:`Context.close` cancels the runs, closes the engine within its time
limit, writes the session, and stops the pool and the key provider. It is
safe to call twice.

**Changing a setting** (:meth:`Context.change_settings`) is decided here,
not in a dialog, so that what each change does is tested without a
display. A change is in force at once where the app can apply it while it
runs, and saved as a job:

* the tries a request gets: for every run started afterwards, in every tab
  (a run already going keeps the settings it started with);
* the limit on requests in flight: saved, used from the next start (the
  engine in use keeps the limit it was made with;
  :meth:`Context.limit_waits_for_restart` says when the two differ);
* appearance and the table headers: the window and the tables, told by
  :meth:`Context.listen_settings`;
* which tab is in front at start: read by
  :meth:`cendat_gui.tabs.Tabs.restore` at the next start (every earlier tab
  comes back either way); a new query's "margins of error and annotations": read when a
  new query is begun (an existing draft never changes).

Saves are made one at a time, newest state last: a change made while a
save is under way is written by one more save once it ends, and everyone
waiting is told the outcome of the save that wrote their change. A save
that fails leaves the change in force for this session and says why
(:attr:`Context.settings_problem`). Closing writes the settings in force
if the last save did not (a change made just before quitting is kept).

:func:`create` makes a context from its parts (tests give a test engine, an
in-memory keychain and a temporary folder); :func:`for_app` makes the app's
own (the engine over the Census API, :func:`cendat.engine.create_engine`,
given the key the provider holds once it is loaded; the key dialog's check
is the engine's :meth:`~cendat.engine.Engine.check_credential`);
:func:`for_demo` the demo's (the test kit's engine over the fake API, a
fabricated key, a keychain held in memory and a throwaway folder).
"""

from __future__ import annotations

import dataclasses
import logging
import shutil
import threading
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from cendat.contracts import EngineSettings, RunSettings
from cendat.engine import Credential, create_engine

from . import applog
from .errors import describe
from .jobs import JobRunner, Outcome, Owner
from .store.guard import KeyGuard
from .store.key import CHECK_TIME_LIMIT, CredentialProvider
from .store.library import Library, open_library
from .store.paths import Layout, data_dir
from .store.session import SessionStore, SessionWriter
from .store.settings import Settings, read_settings, save_settings
from .store import StoreError
from .store import atomic
from .tabs import ArchiveOps, Tabs

log = logging.getLogger("cendat_gui.context")

#: How long closing waits for the engine (its own bound on cancel to end).
ENGINE_CLOSE_LIMIT = 5.0
#: How long closing waits for the session file to be written.
SESSION_CLOSE_LIMIT = 5.0
#: How long closing waits for a save of the settings already under way.
SETTINGS_CLOSE_LIMIT = 2.0

#: The settings the app lets a user change today, in the settings record's
#: names. "Restore defaults" puts back exactly these; the others (the
#: library, the large-result threshold, clean-up, the map) are kept as they
#: are in the file until the features they belong to exist.
SHOWN_SETTINGS = ("requests_in_flight", "retries_per_request", "appearance", "open_at_start", "headers",
                  "attributes")
#: The bounds the settings record accepts for its two numbers (held equal
#: to the record's own checks by a test).
REQUESTS_IN_FLIGHT_BOUNDS = (1, 256)
RETRIES_BOUNDS = (0, 10)


def with_setting(settings: Settings, name: str, value: Any) -> Settings:
    """``settings`` with ``name`` set to ``value``. ``ValueError`` when the
    settings record refuses it, its message the reason in words (never
    the value itself, which may be anything)."""
    if name not in SHOWN_SETTINGS:
        raise ValueError(f"There is no setting named {name!r} to change here.")
    try:
        return dataclasses.replace(settings, **{name: value})
    except ValueError as exc:
        text = str(exc)
        raise ValueError((text[:1].upper() + text[1:]).rstrip(".") + ".") from None


def shown_defaults(settings: Settings) -> Settings:
    """``settings`` with the settings a user can change here
    (:data:`SHOWN_SETTINGS`) back at their defaults, and the rest as they
    are."""
    defaults = Settings()
    return dataclasses.replace(settings, **{name: getattr(defaults, name) for name in SHOWN_SETTINGS})


class KeyNotChecked(Exception):
    """The Census API gave no answer that says whether it accepts a key (no
    reply, a timeout, an error page, the check cancelled). Its message is
    the engine's reason, which never holds the key."""


def engine_check(engines: list, timeout: float = CHECK_TIME_LIMIT) -> Callable[[Credential], bool]:
    """The key dialog's check over the app's engine (``engines[0]``, once
    made): True when the service accepts the key, False when it refuses
    it, :class:`KeyNotChecked` when it could not say
    (:meth:`cendat.engine.Engine.check_credential`). ``timeout`` is the
    app's own limit on a check (the key provider's), given to the engine,
    so that the engine gives the request up when the app stops waiting and
    nothing of it stays in flight. ``cancel`` is the key dialog's token: a
    cancelled dialog ends the engine's request at once."""

    def check(credential: Credential, *, cancel: Any = None) -> bool:
        outcome = engines[0].check_credential(credential, cancel=cancel, timeout=timeout)
        if outcome.accepted:
            return True
        if outcome.refused:
            return False
        raise KeyNotChecked(outcome.reason)

    return check


class Context:
    """See the module docstring. Made by :func:`create`."""

    def __init__(self, *, root: Path, engine: Any, keys: CredentialProvider, jobs: JobRunner, settings: Settings,
                 settings_problems: tuple, engine_keyed: bool, samples: tuple, demo: Any = None,
                 app_log: Optional[applog.AppLog] = None, throwaway: bool = False,
                 session_ops: Any = None) -> None:
        self.root = root
        self.layout = Layout(root).create()
        self.engine = engine
        self.keys = keys
        self.jobs = jobs
        self.settings = settings
        self.settings_problems = settings_problems
        self.engine_keyed = engine_keyed
        self.samples = samples
        self.demo = demo
        self.log = app_log
        self.throwaway = throwaway
        self.guard = KeyGuard(keys.credentials)
        # The store's operations, with the rule that a tab's archive is moved
        # only once the result loaded from it is closed (tabs.ArchiveOps).
        ops = ArchiveOps(session_ops or atomic.DEFAULT_OPS, lambda tab_id: self.tabs.before_archive_moved(tab_id))
        self.session = SessionStore(root, self.guard, ops=ops)
        self.session_writer = SessionWriter(self.session, on_error=self._session_failed)
        self.library: Optional[Library] = None
        self.library_problem: Optional[str] = None
        try:
            self.library = open_library(settings, root, self.guard)
        except StoreError as exc:
            self.library_problem = exc.message
        self.run_settings = RunSettings(retries=settings.retries_per_request)
        #: The engine's shared limit on requests in flight, as the app set it.
        self.engine_limit = settings.requests_in_flight
        self.owner = Owner("context")
        self.tabs = Tabs(self)
        self.closed = False
        self._outstanding: tuple = ()
        #: Counts the keys given to the engine: a failure a new key could fix
        #: is fixable once this has moved past the count it was seen at.
        self.key_epoch = 0
        #: The key provider's last outcome the app saw (a
        #: :class:`~cendat_gui.store.key.KeyOutcome`: words, never the key),
        #: or None before any.
        self.key_outcome: Any = None
        self._settings_listeners: list = []
        #: The settings as last written to the file (those read at start
        #: until a save succeeds), and why the last save failed, if it did.
        self.settings_saved = settings
        self.settings_problem: Optional[str] = None
        self._save_revision = 0
        self._save_running = False
        self._save_waiters: list = []  # (on_done, owner)
        self._save_handle: Any = None
        self._written_lock = threading.Lock()
        self._written: Settings = settings  # what the file holds, as this process last wrote it
        #: How many saves of the settings file were started (tests).
        self.settings_saves = 0

    def requests_in_flight(self) -> tuple:
        """``(in flight now, the limit)``: the requests every tab's runs, the
        key check and the catalog have on the wire, and the limit they share
        (two cheap reads of the engine, safe on the window's thread)."""
        engine = self.engine
        try:
            return int(engine.sends_in_flight), int(engine.sends_limit)
        except Exception:  # noqa: BLE001 - the footer never fails: the limit the app set
            return 0, self.engine_limit

    # -- the key -------------------------------------------------------------------

    def has_key(self) -> bool:
        """Whether a run can be given a key (a key stored or held for this
        session, or one the engine was made with)."""
        return self.engine_keyed or self.keys.credential is not None

    def apply_key(self, on_done: Optional[Callable[[Outcome], Any]] = None, *, owner: Optional[Owner] = None) -> Any:
        """Give the engine the provider's key, as a job (an engine call
        other than ``start`` never runs on the window's thread). Once the
        engine has it, the tabs are told (:meth:`~cendat_gui.tabs.Tabs.key_changed`:
        a preview that waited for a key is made again); ``on_done`` is then
        called unless ``owner`` has closed. The job is the context's: the
        provider already holds the key, so the engine is given it even if
        the dialog that asked has gone."""
        credential = self.keys.credential
        engine = self.engine

        def work(_token: Any) -> bool:
            engine.set_credential(credential)
            self.key_epoch += 1
            return credential is not None

        def done(outcome: Outcome) -> None:
            if not self.closed and not outcome.cancelled:
                self.tabs.key_changed()
            if on_done is not None and not (owner is not None and owner.closed):
                on_done(outcome)

        return self.jobs.submit("set key", work, done, owner=self.owner)

    def note_key_outcome(self, outcome: Any) -> None:
        """Remember the key provider's last outcome (what the settings show
        as the outcome of the last check). Words only: an outcome never
        holds the key."""
        if outcome is not None:
            self.key_outcome = outcome

    def load_key(self) -> Any:
        """Read the stored key at start (on the key provider's thread) and,
        if there is one, give it to the engine (as a job)."""

        def loaded(outcome: Outcome) -> None:
            if outcome.ok:
                self.note_key_outcome(outcome.value)
            if outcome.ok and outcome.value is not None and outcome.value.kind == "loaded":
                self.apply_key()

        return self.jobs.watch("load key", self.keys.load(), loaded, owner=self.owner)

    def remove_key(self, on_done: Optional[Callable[[Outcome], Any]] = None, *, owner: Optional[Owner] = None) -> Any:
        """Remove the key: from the keychain and memory (the provider, on its
        own thread), then from the engine (a job), so runs started
        afterwards have none; a run already going keeps the key it started
        with. ``on_done(outcome)``, its value the provider's
        :class:`~cendat_gui.store.key.KeyOutcome`, is called once both are
        done, unless ``owner`` has closed meanwhile; the removal itself is
        finished whatever becomes of the owner."""

        def tell(outcome: Outcome) -> None:
            if on_done is not None and not (owner is not None and owner.closed):
                on_done(outcome)

        def removed(outcome: Outcome) -> None:
            if outcome.ok:
                self.note_key_outcome(outcome.value)
            if self.closed:
                return
            self.apply_key(lambda _given: tell(outcome), owner=self.owner)

        return self.jobs.watch("remove key", self.keys.delete(), removed, owner=self.owner)

    # -- settings ------------------------------------------------------------------

    def listen_settings(self, listener: Callable[[Settings, Settings], Any]) -> Callable[[], None]:
        """``listener(before, after)`` is called on the window's thread after
        every change of the settings in force. Returns the function that
        stops it (a dialog or a table that closes calls it)."""
        self._settings_listeners.append(listener)

        def stop() -> None:
            try:
                self._settings_listeners.remove(listener)
            except ValueError:
                pass

        return stop

    def limit_in_use(self) -> int:
        """The limit on requests in flight the engine in use has."""
        return self.requests_in_flight()[1]

    def limit_waits_for_restart(self) -> bool:
        """The saved limit on requests in flight is not the engine's: it is
        used from the next start."""
        return self.settings.requests_in_flight != self.limit_in_use()

    @property
    def saving_settings(self) -> bool:
        """A save of the settings file is under way or waiting."""
        return self._save_running

    def change_settings(self, settings: Settings, on_done: Optional[Callable[[Outcome], Any]] = None, *,
                        owner: Optional[Owner] = None) -> None:
        """Use ``settings`` from now on (see the module docstring for what
        each change does and when), and save them as a job. ``on_done``
        (on the window's thread) receives the outcome of the save that
        wrote this change, or of a later one that wrote a newer state;
        never once ``owner`` has closed. Called on the window's thread."""
        if not isinstance(settings, Settings):
            raise TypeError("change_settings takes a Settings value")
        before = self.settings
        self.settings = settings
        if settings.retries_per_request != before.retries_per_request:
            self.run_settings = RunSettings(retries=settings.retries_per_request)
            self.tabs.use_run_settings(self.run_settings)
        for listener in list(self._settings_listeners):
            try:
                listener(before, settings)
            except Exception:  # noqa: BLE001 - one listener's fault does not stop the others
                log.exception("a settings listener failed")
        self._save_revision += 1
        self._save_waiters.append((on_done, owner))
        if not self._save_running:
            self._start_save()

    def restore_default_settings(self, on_done: Optional[Callable[[Outcome], Any]] = None, *,
                                 owner: Optional[Owner] = None) -> None:
        """Put the settings a user can change back at their defaults
        (:func:`shown_defaults`); the key is not touched."""
        self.change_settings(shown_defaults(self.settings), on_done, owner=owner)

    def _start_save(self) -> None:
        settings, revision = self.settings, self._save_revision
        path = self.layout.settings_file
        guard = self.guard
        self._save_running = True
        self.settings_saves += 1

        def work(_token: Any) -> Settings:
            save_settings(path, settings, guard)
            with self._written_lock:
                self._written = settings
            return settings

        self._save_handle = self.jobs.submit("save settings", work, lambda outcome: self._saved(outcome, revision))

    def _saved(self, outcome: Outcome, revision: int) -> None:
        self._save_running = False
        if revision != self._save_revision and not self.closed:
            self._start_save()  # a newer state is waiting: its save tells everyone
            return
        if outcome.ok:
            self.settings_saved = outcome.value
            self.settings_problem = None
        elif outcome.error is not None:
            self.settings_problem = describe(outcome.error)
            log.warning("the settings could not be saved: %s", self.settings_problem)
        else:
            self.settings_problem = "The settings were not saved: the app was closing."
        waiters, self._save_waiters = self._save_waiters, []
        for on_done, owner in waiters:
            if on_done is not None and not (owner is not None and owner.closed):
                on_done(outcome)

    def _flush_settings(self) -> None:
        """At close: wait (bounded) for a save under way, then write the
        settings in force if they are not what the file holds. A few
        hundred bytes: within the bounded shutdown."""
        handle = self._save_handle
        if handle is not None:
            handle.cancel()  # a save still queued never starts: it is written here instead
            if handle.started.is_set() and not handle.done.wait(SETTINGS_CLOSE_LIMIT):
                log.warning("a save of the settings did not end within %s s", SETTINGS_CLOSE_LIMIT)
                return
        with self._written_lock:
            written = self._written
        if self.settings == written:
            return
        try:
            save_settings(self.layout.settings_file, self.settings, self.guard)
            with self._written_lock:
                self._written = self.settings
        except Exception as exc:  # noqa: BLE001 - closing goes on; said in the log
            log.warning("the settings could not be saved at close: %s", describe(exc))

    def _session_failed(self, error: StoreError) -> None:
        log.warning("the session could not be written: %s", error.message)

    # -- closing -------------------------------------------------------------------

    def close(self, timeout: float = ENGINE_CLOSE_LIMIT) -> tuple:
        """See the module docstring. Returns what the engine reported still
        outstanding at its time limit."""
        if self.closed:
            return self._outstanding
        self.closed = True
        self.owner.close()
        self.tabs.cancel_all()
        self.tabs.shutdown()
        try:
            self._outstanding = tuple(self.engine.close(timeout))
        except Exception:  # noqa: BLE001 - closing goes on
            log.exception("the engine did not close cleanly")
        if self.demo is not None:
            self.demo.release()
        if not self.session_writer.close(SESSION_CLOSE_LIMIT):
            log.warning("the session file was not written within %s s", SESSION_CLOSE_LIMIT)
        self._flush_settings()
        self.keys.close()
        self.jobs.close(timeout=1.0)
        if self.log is not None:
            self.log.close()
        if self.throwaway:
            shutil.rmtree(self.root, ignore_errors=True)
        return self._outstanding


def create(root: Any, *, engine_factory: Callable[[EngineSettings], Any], check_key: Callable[[Credential], bool],
           keychain_backend: Any = None, samples: tuple = (), demo: Any = None, engine_keyed: bool = False,
           open_log: bool = True, throwaway: bool = False, keychain_time_limit: Optional[float] = None,
           workers: Optional[int] = None, session_ops: Any = None) -> Context:
    """A context over the data directory ``root``. The settings are read
    here (a small file, before any window exists); a settings file that
    cannot be used gives the defaults and a problem to show."""
    root = Path(root)
    Layout(root).create()
    try:
        read = read_settings(root / "settings.json")
        settings, problems = read.settings, read.problems
    except StoreError as exc:
        settings, problems = Settings(), (exc.message,)
    kwargs: dict = {"backend": keychain_backend}
    if keychain_time_limit is not None:
        kwargs["time_limit"] = keychain_time_limit
    keys = CredentialProvider(check_key, **kwargs)
    jobs = JobRunner(workers=workers) if workers else JobRunner()
    app_log = applog.open_log(root, keys.credentials) if open_log else None
    engine = engine_factory(EngineSettings(max_in_flight=settings.requests_in_flight))
    log.info("started: data folder %s; %s", root, "demo" if demo is not None else "the app")
    return Context(root=root, engine=engine, keys=keys, jobs=jobs, settings=settings, settings_problems=tuple(problems),
                   engine_keyed=engine_keyed, samples=tuple(samples), demo=demo, app_log=app_log, throwaway=throwaway,
                   session_ops=session_ops)


def for_app(override: Any = None, *, transport: Any = None, keychain_backend: Any = None) -> Context:
    """The app's context: its data directory, the system keychain, and the
    engine over the Census API (:func:`cendat.engine.create_engine`, with
    the app's limit on requests in flight). The engine is made without a
    key; the provider's key is given to it once loaded
    (:meth:`Context.load_key`), and a key entered later when it is kept.
    The key dialog's check is the engine's (:func:`engine_check`).
    ``transport`` and ``keychain_backend`` are for tests: the test kit's
    fake services at the transport, a keychain held in memory."""
    from .samples import samples

    engines: list = []

    def make(settings: EngineSettings) -> Any:
        engine = create_engine(None, settings=settings, transport=transport)
        engines.append(engine)
        return engine

    return create(data_dir(override), engine_factory=make, check_key=engine_check(engines, timeout=CHECK_TIME_LIMIT),
                  keychain_backend=keychain_backend, samples=samples())


class MemoryKeychain:
    """A keychain held in memory, for the demo (never the system's)."""

    priority = 1

    def __init__(self) -> None:
        self._store: dict = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def get_password(self, service: str, username: str) -> Any:
        return self._store.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        from keyring.errors import PasswordDeleteError

        if self._store.pop((service, username), None) is None:
            raise PasswordDeleteError("not found")


def for_demo(folder: Any = None, *, large_rows: int = 50_000, root: Any = None) -> Context:
    """The demo's context (see :mod:`cendat_gui.demo`). ``folder``: where its
    throwaway data directory goes (a new temporary folder by default; it is
    deleted at close). ``root``: a data directory to use instead, kept at
    close (the app's data-folder override names one)."""
    from .demo import Demo

    demo = Demo(large_rows=large_rows)
    throwaway = root is None
    root = Path(tempfile.mkdtemp(prefix="cendat-demo-", dir=folder)) if root is None else Path(root)
    return create(root, engine_factory=lambda settings: demo.engine(settings), check_key=demo.check_key,
                  keychain_backend=MemoryKeychain(), samples=demo.samples, demo=demo, engine_keyed=True,
                  throwaway=throwaway)
