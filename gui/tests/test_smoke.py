import json
import subprocess
import sys
import textwrap
import time

from keyring.backends import fail

from cendat_gui.fetch import FetchJob
from cendat_gui.keychain import Keychain
from cendat_gui.smoke import run_smoke


def _window_ok():
    return {"ok": True}


def test_passes_and_hides_the_throwaway_value(tmp_path, server, memory_keychain, monkeypatch):
    keychain, backend = memory_keychain
    values = []
    original = backend.set_password

    def spy(service, username, password):
        values.append(password)
        original(service, username, password)

    backend.set_password = spy
    report_path = tmp_path / "r" / "report.json"
    code = run_smoke(
        report_path,
        make_job=lambda: FetchJob(f"{server}/catalog"),
        keychain=keychain,
        window_step=_window_ok,
    )
    text = report_path.read_text()
    report = json.loads(text)
    assert code == 0
    assert report["passed"] is True
    assert report["steps"]["fetch"]["dataset_count"] == 7
    assert report["steps"]["export"]["ok"] is True
    assert report["steps"]["keychain"]["status"] == "ok"
    assert report["ca_bundle"]["exists"] is True
    assert report["frozen"] is False
    assert values and values[0] not in text
    assert backend.store == {}


def test_unavailable_keychain_does_not_fail(tmp_path, server):
    report_path = tmp_path / "report.json"
    code = run_smoke(
        report_path,
        make_job=lambda: FetchJob(f"{server}/catalog"),
        keychain=Keychain(backend=fail.Keyring()),
        window_step=_window_ok,
    )
    report = json.loads(report_path.read_text())
    assert code == 0
    assert report["steps"]["keychain"]["status"] == "unavailable"


def test_fetch_failure_fails_the_run(tmp_path, server, memory_keychain):
    keychain, _ = memory_keychain
    report_path = tmp_path / "report.json"
    code = run_smoke(
        report_path,
        make_job=lambda: FetchJob(f"{server}/error"),
        keychain=keychain,
        window_step=_window_ok,
    )
    report = json.loads(report_path.read_text())
    assert code == 1
    assert report["passed"] is False
    assert report["steps"]["fetch"] ["error"] == "HTTPError"
    assert report["steps"]["export"]["ok"] is True


def test_window_failure_fails_the_run(tmp_path, server, memory_keychain):
    keychain, _ = memory_keychain

    def broken():
        raise ImportError("no Qt platform plugin")

    code = run_smoke(
        tmp_path / "report.json",
        make_job=lambda: FetchJob(f"{server}/catalog"),
        keychain=keychain,
        window_step=broken,
    )
    assert code == 1


def test_keychain_error_is_recorded_without_secret(tmp_path, server, memory_keychain):
    keychain, backend = memory_keychain

    def boom(service, username, password):
        raise RuntimeError(f"cannot keep {password}")

    backend.set_password = boom
    report_path = tmp_path / "report.json"
    code = run_smoke(
        report_path,
        make_job=lambda: FetchJob(f"{server}/catalog"),
        keychain=keychain,
        window_step=_window_ok,
    )
    report = json.loads(report_path.read_text())
    assert code == 0
    assert report["steps"]["keychain"]["status"] == "error"
    assert "***" in report["steps"]["keychain"]["message"]


def test_time_limit_holds_and_the_process_exits_with_a_read_still_blocked(tmp_path):
    """The smoke run's fetch limit holds even if freeing the socket does nothing,
    and the process exits although the abandoned read is still blocked."""
    script = textwrap.dedent(
        """
        import http.server, sys, threading, time
        from cendat_gui import fetch, smoke

        class Stall(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "100000")
                self.end_headers()
                self.wfile.write(b"{")
                self.wfile.flush()
                time.sleep(60)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stall)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        fetch._free_socket = lambda sock: None
        url = f"http://127.0.0.1:{srv.server_port}/"
        sys.exit(smoke.run_smoke(
            sys.argv[1],
            make_job=lambda: fetch.FetchJob(url, time_limit=1.0),
            window_step=lambda: {"ok": True},
        ))
        """
    )
    report_path = tmp_path / "report.json"
    started = time.monotonic()
    completed = subprocess.run([sys.executable, "-c", script, str(report_path)], timeout=30, check=False)
    elapsed = time.monotonic() - started
    report = json.loads(report_path.read_text())
    assert completed.returncode == 1
    assert report["steps"]["fetch"]["error"] == "FetchTimedOut"
    assert elapsed < 15
