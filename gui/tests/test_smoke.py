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
    and the process exits although the abandoned read is still blocked.
    The window and keychain steps are stubbed: this tests only the fetch."""
    script = textwrap.dedent(
        """
        import faulthandler, http.server, sys, threading, time
        faulthandler.dump_traceback_later(25, exit=True)  # a hang prints every stack
        from keyring.backends import fail
        from cendat_gui import fetch, smoke
        from cendat_gui.keychain import Keychain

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
            keychain=Keychain(backend=fail.Keyring()),
            window_step=lambda: {"ok": True},
        ))
        """
    )
    report_path = tmp_path / "report.json"
    started = time.monotonic()
    completed = subprocess.run(
        [sys.executable, "-c", script, str(report_path)],
        timeout=30, check=False, capture_output=True, text=True,
    )
    elapsed = time.monotonic() - started
    assert completed.returncode == 1, completed.stderr
    report = json.loads(report_path.read_text())
    assert report["steps"]["fetch"]["error"] == "FetchTimedOut"
    assert elapsed < 15


def test_blocked_keychain_is_reported_timed_out_and_does_not_fail(tmp_path, server, blocking_keychain):
    keychain, _ = blocking_keychain
    report_path = tmp_path / "report.json"
    started = time.monotonic()
    code = run_smoke(
        report_path,
        make_job=lambda: FetchJob(f"{server}/catalog"),
        keychain=keychain,
        window_step=_window_ok,
    )
    report = json.loads(report_path.read_text())
    assert code == 0
    assert report["steps"]["keychain"]["status"] == "timed_out"
    assert report["steps"]["keychain"]["operation"] == "store"
    assert time.monotonic() - started < 5


def test_smoke_process_exits_although_a_thread_never_ends(tmp_path):
    """--smoke ends the process once the report is written, even with a
    non-daemon thread still blocked."""
    script = textwrap.dedent(
        """
        import json, sys, threading
        from cendat_gui import app, smoke

        def fake_run_smoke(report):
            threading.Thread(target=threading.Event().wait).start()  # never ends
            open(report, "w").write(json.dumps({"passed": True}))
            return 0

        smoke.run_smoke = fake_run_smoke
        app.main(["--smoke", sys.argv[1]])
        print("not reached")
        """
    )
    report_path = tmp_path / "report.json"
    completed = subprocess.run(
        [sys.executable, "-c", script, str(report_path)],
        timeout=30, check=False, capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert "not reached" not in completed.stdout
    assert json.loads(report_path.read_text()) == {"passed": True}


def test_a_hung_smoke_run_dumps_every_stack_and_ends(tmp_path):
    script = textwrap.dedent(
        """
        import sys, time
        from cendat_gui import app, smoke

        def hung_run_smoke(report):
            time.sleep(60)

        smoke.HANG_LIMIT = 1.0
        smoke.run_smoke = hung_run_smoke
        app.main(["--smoke", sys.argv[1]])
        """
    )
    started = time.monotonic()
    completed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "report.json")],
        timeout=30, check=False, capture_output=True, text=True,
    )
    assert time.monotonic() - started < 15
    assert completed.returncode != 0
    assert "Timeout" in completed.stderr
    assert "hung_run_smoke" in completed.stderr
