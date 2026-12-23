"""What the window tests share: a recording engine double, a fake
keychain, and a fixture that builds the app's context and window over the
test kit's engine, offscreen, failing the test on any Qt warning, any
exception raised in a slot, and any blocking engine or keychain call made
on the window's thread."""

from __future__ import annotations

import sys
import threading
import time
from typing import Any

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QEvent, QtMsgType, qInstallMessageHandler  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cendat.engine import Credential  # noqa: E402
from cendat.testing import TEST_KEY, ReferenceEngine  # noqa: E402

from cendat_gui import context as context_module  # noqa: E402
from cendat_gui.context import MemoryKeychain  # noqa: E402
from cendat_gui.shell.main_window import MainWindow  # noqa: E402
from cendat_gui.theme.apply import apply_theme  # noqa: E402

BOUND = 15.0
#: Give this as a context's scenario for the engine over the fake services
#: (:func:`cendat.engine.create_engine` with the kit's fake Census API).
SERVICE = "fake service"
#: Engine calls that may block: never on the window's thread. ``start`` is
#: made on the pool too (it resolves a plan before it returns).
BLOCKING = ("start", "retry", "plan", "check", "close", "set_credential", "catalog")
#: What the offscreen platform says of itself when a dialog opens; not a
#: problem of the app's (the only Qt message the tests let pass).
OFFSCREEN_NOTES = ("This plugin does not support propagateSizeHints()", "This plugin does not support raise()")


class RecordingEngine:
    """The engine, with the thread of every call kept, and ``retry`` held
    at an event the test can clear."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.calls: list = []
        self.lock = threading.Lock()
        self.retry_gate = threading.Event()
        self.retry_gate.set()
        self.retry_entered = threading.Event()
        self.retry_runs: list = []
        #: ``check`` waits at this gate (open unless a test clears it).
        self.check_gate = threading.Event()
        self.check_gate.set()
        self.check_entered = threading.Event()
        #: ``plan`` waits at this gate (open unless a test clears it).
        self.plan_gate = threading.Event()
        self.plan_gate.set()
        self.plan_entered = threading.Event()
        #: The run settings each ``start`` was given, in order.
        self.started_settings: list = []
        #: Catalog calls held, by name: ``(gate, entered)`` (see :meth:`hold_catalog`).
        self.catalog_gates: dict = {}

    def hold_catalog(self, name: str) -> tuple:
        """Hold every catalog call ``name`` (``products``, ``levels``,
        ``variables``...) at a gate until the test sets it; returns ``(gate,
        entered)``: ``entered`` is set when a call is held."""
        gate, entered = threading.Event(), threading.Event()
        self.catalog_gates[name] = (gate, entered)
        return gate, entered

    def _note(self, name: str) -> None:
        with self.lock:
            self.calls.append((name, threading.current_thread()))

    def on_window_thread(self, main: threading.Thread) -> list:
        with self.lock:
            return [name for name, thread in self.calls if thread is main and name in BLOCKING]

    def names(self) -> list:
        with self.lock:
            return [name for name, _ in self.calls]

    @property
    def catalog(self) -> Any:
        self._note("catalog")
        return RecordingCatalog(self.engine.catalog, self._note, self.catalog_gates)

    def check(self, query: Any, **kwargs: Any) -> Any:
        self._note("check")
        self.check_entered.set()
        assert self.check_gate.wait(BOUND)
        return self.engine.check(query, **kwargs)

    @property
    def sends_in_flight(self) -> int:
        self._note("sends_in_flight")
        return self.engine.sends_in_flight

    @property
    def sends_limit(self) -> int:
        self._note("sends_limit")
        return self.engine.sends_limit

    def set_credential(self, credential: Any) -> None:
        self._note("set_credential")
        self.engine.set_credential(credential)

    def plan(self, query: Any, **kwargs: Any) -> Any:
        self._note("plan")
        self.plan_entered.set()
        assert self.plan_gate.wait(BOUND)
        return self.engine.plan(query, **kwargs)

    def start(self, what: Any, **kwargs: Any) -> Any:
        self._note("start")
        self.started_settings.append(kwargs.get("settings"))
        return self.engine.start(what, **kwargs)

    def retry(self, result: Any, **kwargs: Any) -> Any:
        self._note("retry")
        self.retry_entered.set()
        assert self.retry_gate.wait(BOUND)
        run = self.engine.retry(result, **kwargs)
        self.retry_runs.append(run)
        return run

    def close(self, timeout: float = 5.0) -> tuple:
        self._note("close")
        return self.engine.close(timeout)


class RecordingCatalog:
    """The engine's catalog, with the thread of every call kept (as
    ``catalog``: a catalog read is blocking), each call held at its gate
    when the test holds that call."""

    def __init__(self, catalog: Any, note: Any, gates: Any = None) -> None:
        self._catalog = catalog
        self._note = note
        self._gates = gates if gates is not None else {}

    @property
    def generation(self) -> int:
        return self._catalog.generation

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._catalog, name)
        if not callable(method):
            return method

        def call(*args: Any, **kwargs: Any) -> Any:
            self._note("catalog")
            held = self._gates.get(name)
            if held is not None:
                held[1].set()
                assert held[0].wait(BOUND)
            return method(*args, **kwargs)

        return call


class RecordingKeychain:
    """A keyring backend (the one given, or one held in memory), with the
    thread of every call kept: a keychain call is blocking, and never made
    on the window's thread."""

    def __init__(self, backend: Any) -> None:
        self.backend = backend
        self.lock = threading.Lock()
        self.threads: list = []

    def _note(self, name: str) -> None:
        with self.lock:
            self.threads.append((name, threading.current_thread()))

    def on_window_thread(self, main: threading.Thread) -> list:
        with self.lock:
            return [name for name, thread in self.threads if thread is main]

    @property
    def priority(self) -> Any:
        self._note("priority")
        return self.backend.priority

    def set_password(self, service: str, username: str, password: str) -> None:
        self._note("set_password")
        self.backend.set_password(service, username, password)

    def get_password(self, service: str, username: str) -> Any:
        self._note("get_password")
        return self.backend.get_password(service, username)

    def delete_password(self, service: str, username: str) -> None:
        self._note("delete_password")
        self.backend.delete_password(service, username)


class UnusableKeychain:
    """A keyring backend that says there is no keychain."""

    priority = 0

    def set_password(self, *args: Any) -> None:  # pragma: no cover - never reached
        raise AssertionError("no keychain")

    get_password = delete_password = set_password


def accept_test_key(credential: Any) -> bool:
    return credential.same_as(Credential(TEST_KEY))


def pump(app: QApplication, predicate: Any, timeout: float = BOUND) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    app.processEvents()
    assert predicate(), "condition not reached in time"
    return True


def checked(tab: Any) -> Any:
    """The check of the tab's query has come back (Run waits for it)."""
    return lambda: tab.pane is None or not tab.pane.checking


def run_checked(harness: "Harness", window: MainWindow, tab: Any) -> None:
    """Run the tab once the check of its query has come back."""
    harness.pump(checked(tab))
    window.run_tab(tab)


def click_run(harness: "Harness", page: Any) -> None:
    """Press Run once it can be pressed (its check has come back)."""
    harness.pump(lambda: page.run_button.isEnabled())
    page.run_button.click()


class Harness:
    """Builds contexts and windows; checks and closes them at the end."""

    def __init__(self, app: QApplication) -> None:
        self.app = app
        self.made: list = []  # (ctx, window, engine)
        self.answers: list = []  # what confirm() was asked
        self.answer = True
        self.keychains: list = []  # every context's keychain, with the threads of its calls

    def confirm(self, title: str, text: str) -> bool:
        self.answers.append((title, text))
        return self.answer

    def context(self, root: Any, scenario: Any, *, keyed: bool = True, backend: Any = None, check: Any = None,
                credential: Any = None, session_ops: Any = None, keychain_time_limit: float = 5.0,
                accepted_keys: Any = None) -> Any:
        engines: list = []

        def factory(settings: Any) -> RecordingEngine:
            given = credential if credential is not None else (Credential(TEST_KEY) if keyed else None)
            if scenario == SERVICE:
                # The production assembly over the test kit's fake services.
                from cendat.engine import create_engine
                from cendat.testing.fake_api import FakeCensusAPI
                from cendat.testing.transport import FakeTransport
                from cendat.testing.world import World

                # ``accepted_keys``: the keys the fake service knows (None: every key).
                self.transport = FakeTransport(FakeCensusAPI(World(), accepted_keys=accepted_keys))
                inner = create_engine(given, settings=settings, transport=self.transport)
            else:
                inner = ReferenceEngine(scenario, given, settings=settings)
            engine = RecordingEngine(inner)
            engines.append(engine)
            return engine

        keychain = RecordingKeychain(backend if backend is not None else MemoryKeychain())
        ctx = context_module.create(root, engine_factory=factory, check_key=check or accept_test_key,
                                    keychain_backend=keychain, engine_keyed=keyed,
                                    keychain_time_limit=keychain_time_limit, session_ops=session_ops)
        self.keychains.append(keychain)
        return ctx

    def window(self, ctx: Any, *, restore: bool = True) -> MainWindow:
        window = MainWindow(ctx, confirm=self.confirm, choose_file=lambda: "", restore=restore)
        window.show()
        self.made.append((ctx, window, ctx.engine))
        return window

    def launch(self, root: Any, scenario: Any, **kwargs: Any) -> tuple:  # noqa: D102
        ctx = self.context(root, scenario, **kwargs)
        window = self.window(ctx)
        pump(self.app, lambda: ctx.tabs.restored and ctx.tabs.tabs)
        return ctx, window

    def pump(self, predicate: Any, timeout: float = BOUND) -> bool:
        return pump(self.app, predicate, timeout)

    def quit(self, window: MainWindow) -> None:
        if window.finished:
            return
        window.begin_quit()
        self.pump(lambda: window.finished, 30.0)

    def check_and_close(self) -> list:
        main = threading.main_thread()
        problems = []
        for ctx, window, engine in self.made:
            self.quit(window)
            problems += [f"{name} on the window's thread" for name in engine.on_window_thread(main)]
        for keychain in self.keychains:
            problems += [f"keychain {name} on the window's thread" for name in keychain.on_window_thread(main)]
        for _ctx, window, _engine in self.made:
            window.deleteLater()
        self.app.processEvents()
        # processEvents() does not delete what deleteLater() asked for at
        # this loop level: delete the windows now, so that the next test's
        # style sheet is not applied to every window of the earlier ones.
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        return problems


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication(["cendat-test"])
    app.setQuitOnLastWindowClosed(False)
    apply_theme(app, "dark")
    return app


@pytest.fixture
def harness(qapp: QApplication):
    """The fixture of every window test (see the module docstring)."""
    warnings: list = []
    errors: list = []

    def handler(kind: Any, _context: Any, message: str) -> None:
        if kind in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
            if message in OFFSCREEN_NOTES:
                return
            warnings.append(message)

    previous_handler = qInstallMessageHandler(handler)
    previous_hook = sys.excepthook

    def hook(kind: Any, exc: BaseException, tb: Any) -> None:
        errors.append(exc)

    sys.excepthook = hook
    h = Harness(qapp)
    h.errors = errors
    try:
        yield h
        problems = h.check_and_close()
    finally:
        sys.excepthook = previous_hook
        qInstallMessageHandler(previous_handler)
        apply_theme(qapp, "dark")
    assert not errors, f"exceptions in slots: {errors!r}"
    assert not warnings, f"Qt warnings: {warnings!r}"
    assert not problems, problems
