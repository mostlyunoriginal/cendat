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


# -- subprocess tests -----------------------------------------------------------
#
# Each child arms the app's Watchdog, so a hang ends it with WATCHDOG_EXIT (86),
# a status no legitimate outcome uses, after dumping every thread's stack.
# Every assertion shows the child's stdout and stderr. Outer limits are
# generous: a cold start of a fresh interpreter can be slow on CI runners; the
# tests assert on the timings the child records itself.

CHILD_WATCHDOG = 180
OUTER_TIMEOUT = 240


def _run_child(script: str, *args: str) -> tuple[subprocess.CompletedProcess, float]:
    spawned_at = time.time()
    completed = subprocess.run(
        [sys.executable, "-c", script, *args],
        timeout=OUTER_TIMEOUT, check=False, capture_output=True, text=True,
    )
    return completed, spawned_at


def _shown(completed: subprocess.CompletedProcess) -> str:
    return (
        f"\nexit status: {completed.returncode}"
        f"\n--- child stdout ---\n{completed.stdout}"
        f"\n--- child stderr ---\n{completed.stderr}"
    )


def _read_report(path, completed) -> dict:
    assert path.is_file(), "the child wrote no report" + _shown(completed)
    return json.loads(path.read_text())


CHILD_PRELUDE = """
import sys, time
def stage(message):
    sys.stderr.write(f"[child {time.time():.3f}] {message}\\n")
    sys.stderr.flush()
stage("interpreter started")
from cendat_gui.watchdog import Watchdog
Watchdog(%d).start()
stage("watchdog armed")
""" % CHILD_WATCHDOG


def test_time_limit_holds_and_the_process_exits_with_a_read_still_blocked(tmp_path):
    """The smoke run's fetch limit holds even if freeing the socket does nothing,
    and the process exits although the abandoned read is still blocked.
    The window and keychain steps are stubbed: this tests only the fetch."""
    script = CHILD_PRELUDE + textwrap.dedent(
        """
        import http.server, threading
        stage("importing keyring.backends.fail")
        from keyring.backends import fail
        stage("importing cendat_gui.fetch, smoke, keychain")
        from cendat_gui import fetch, smoke
        from cendat_gui.keychain import Keychain
        stage(f"imports done; PySide6 loaded: {'PySide6' in sys.modules}")

        class Stall(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "100000")
                self.end_headers()
                self.wfile.write(b"{")
                self.wfile.flush()
                time.sleep(600)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stall)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        stage("server up")
        fetch._free_socket = lambda sock: None
        url = f"http://127.0.0.1:{srv.server_port}/"
        code = smoke.run_smoke(
            sys.argv[1],
            make_job=lambda: fetch.FetchJob(url, time_limit=1.0),
            keychain=Keychain(backend=fail.Keyring()),
            window_step=lambda: {"ok": True},
            trace=stage,
        )
        stage(f"run_smoke returned {code}; PySide6 loaded: {'PySide6' in sys.modules}; exiting")
        sys.exit(code)
        """
    )
    report_path = tmp_path / "report.json"
    completed, _ = _run_child(script, str(report_path))
    exited_at = time.time()
    assert completed.returncode != 86, "the child's watchdog fired" + _shown(completed)
    assert completed.returncode == 1, _shown(completed)
    report = _read_report(report_path, completed)
    fetch_step = report["steps"]["fetch"]
    assert fetch_step["error"] == "FetchTimedOut", _shown(completed)
    # The 1-second limit held, measured by the child itself.
    assert 0.9 <= fetch_step["step_seconds"] < 5, _shown(completed)
    # The process ended soon after the report although the read is still blocked.
    assert exited_at - report["written_at"] < 20, _shown(completed)
    # Nothing in this run loaded Qt.
    assert report["qt"] == {"pyside6": "not loaded", "qt": "not loaded"}, _shown(completed)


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

        def fake_run_smoke(report, **kwargs):
            threading.Thread(target=threading.Event().wait).start()  # never ends
            open(report, "w").write(json.dumps({"passed": True}))
            return 0

        smoke.run_smoke = fake_run_smoke
        app.main(["--smoke", sys.argv[1]])
        print("not reached")
        """
    )
    report_path = tmp_path / "report.json"
    completed, _ = _run_child(script, str(report_path))
    assert completed.returncode == 0, _shown(completed)
    assert "not reached" not in completed.stdout, _shown(completed)
    assert _read_report(report_path, completed) == {"passed": True}


def test_a_hung_smoke_run_dumps_every_stack_and_exits_with_the_watchdog_status(tmp_path):
    script = textwrap.dedent(
        """
        import sys, time
        from cendat_gui import app, smoke

        def hung_run_smoke(report, **kwargs):
            time.sleep(600)

        smoke.HANG_LIMIT = 1.0
        smoke.run_smoke = hung_run_smoke
        app.main(["--smoke", sys.argv[1]])
        """
    )
    completed, _ = _run_child(script, str(tmp_path / "report.json"))
    assert completed.returncode == 86, _shown(completed)
    assert "[watchdog] no result after 1 s" in completed.stderr, _shown(completed)
    assert "hung_run_smoke" in completed.stderr, _shown(completed)


def test_plain_modules_and_a_stubbed_smoke_run_do_not_import_qt(tmp_path):
    script = CHILD_PRELUDE + textwrap.dedent(
        """
        import cendat_gui.export, cendat_gui.fetch, cendat_gui.info, cendat_gui.keychain
        import cendat_gui.limits, cendat_gui.smoke, cendat_gui.watchdog
        print("after imports:", "PySide6" in sys.modules)
        from keyring.backends import fail
        from cendat_gui import info, smoke
        from cendat_gui.keychain import Keychain

        class Job:
            url = "stub"
            def run(self):
                raise RuntimeError("stubbed")

        info.environment()
        smoke.run_smoke(
            sys.argv[1], make_job=Job, keychain=Keychain(backend=fail.Keyring()),
            window_step=lambda: {"ok": True}, trace=stage,
        )
        print("after run_smoke:", "PySide6" in sys.modules)
        """
    )
    completed, _ = _run_child(script, str(tmp_path / "report.json"))
    assert completed.returncode == 0, _shown(completed)
    assert "after imports: False" in completed.stdout, _shown(completed)
    assert "after run_smoke: False" in completed.stdout, _shown(completed)
