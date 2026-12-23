import http.server
import json
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

CATALOG = {"dataset": [{"title": f"d{i}"} for i in range(7)]}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/catalog":
            body = json.dumps(CATALOG).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/notcatalog":
            body = b'{"something": "else"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/error":
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/stall":
            # Headers and a first chunk, then nothing for longer than any test waits.
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            self.wfile.write(b"{" + b" " * 2048)
            self.wfile.flush()
            self.server.stall_release.wait(20)
        elif self.path == "/late":
            # Part of a valid catalog, then the rest once the test releases it.
            body = json.dumps(CATALOG).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[:10])
            self.wfile.flush()
            self.server.late_release.wait(20)
            self.wfile.write(body[10:])
            self.wfile.flush()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def server(request):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.stall_release = threading.Event()
    srv.late_release = threading.Event()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        request.node.http_server = srv
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.stall_release.set()
        srv.late_release.set()
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def _memory_keyring_class():
    from keyring.errors import PasswordDeleteError

    # Not a KeyringBackend subclass: those register themselves with keyring
    # and could be picked as the default backend later in the session.
    class MemoryKeyring:
        priority = 1

        def __init__(self):
            self.store = {}
            # Cleared: every call blocks until the test sets it (like a keychain
            # waiting for a prompt nobody can answer).
            self.gate = threading.Event()
            self.gate.set()

        def _wait(self):
            self.gate.wait(30)

        def set_password(self, service, username, password):
            self._wait()
            self.store[(service, username)] = password

        def get_password(self, service, username):
            self._wait()
            return self.store.get((service, username))

        def delete_password(self, service, username):
            self._wait()
            try:
                del self.store[(service, username)]
            except KeyError:
                raise PasswordDeleteError("not found") from None

    return MemoryKeyring


@pytest.fixture
def memory_keychain():
    from cendat_gui.keychain import Keychain

    backend = _memory_keyring_class()()
    return Keychain(backend=backend), backend


@pytest.fixture
def blocking_keychain():
    """A keychain whose backend calls block until the gate opens; limit 0.3 s."""
    from cendat_gui.keychain import Keychain

    backend = _memory_keyring_class()()
    backend.gate.clear()
    try:
        yield Keychain(backend=backend, time_limit=0.3), backend
    finally:
        backend.gate.set()


def wait_until(predicate, timeout=5.0, app=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture(scope="session", autouse=True)
def _fonts_populated_once():
    """Populate the font database once, before any test installs a Qt
    message handler. The platform says some things only the first time a
    process lays out text (offscreen Qt on Windows, for one, reports that
    PySide6 ships no fonts folder); said here, they are never attributed to
    whichever test happens to lay out text first. Nothing is filtered: a
    message a test causes still reaches its handler."""
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:  # the plain tests run without Qt as well
        yield
        return
    from cendat_gui.shell.widgets import label
    from cendat_gui.theme.apply import apply_theme

    app = QApplication.instance() or QApplication(["cendat-test"])
    app.setQuitOnLastWindowClosed(False)
    apply_theme(app, "dark")
    probe = label("cendat")
    probe.show()
    probe.adjustSize()
    app.processEvents()
    probe.close()
    probe.deleteLater()
    app.processEvents()
    yield
