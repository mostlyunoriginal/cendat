"""Non-interactive smoke run for CI and for checking a build on a real machine.

``run_smoke`` does each step, records ``ok`` or the error, writes a JSON
report and returns the exit status: 0 only if the window step, the fetch and
the export succeeded. The keychain step is recorded but never fails the run,
because CI runners differ in what keychain they offer.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path

from . import info
from .export import SAMPLE_ROWS, write_sample
from .fetch import FetchJob
from .keychain import Keychain, KeychainTimedOut, KeychainUnavailable

FETCH_TIME_LIMIT = 30.0
# A hang anywhere in a --smoke run dumps every thread's stack and ends the
# process (status WATCHDOG_EXIT) after this long; a normal run takes well
# under 10 seconds once Qt is loaded.
HANG_LIMIT = 90.0
REQUIRED_STEPS = ("window", "fetch", "export")


def _error(exc: BaseException, secret: str | None = None) -> dict[str, object]:
    message = str(exc)
    if secret:
        message = message.replace(secret, "***")
    return {"ok": False, "error": type(exc).__name__, "message": message}


#: How long the window step waits for the demo window to close.
WINDOW_CLOSE_LIMIT = 20.0


def step_window() -> dict[str, object]:
    """Build the app's main window over the demo's context (the test kit's
    engine, no network, no keychain, a throwaway folder) without showing
    it, then close it as the app does: the context closed off the window's
    thread."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    import_started = time.monotonic()
    from PySide6.QtWidgets import QApplication

    from .context import for_demo
    from .shell.main_window import MainWindow
    from .theme.apply import apply_theme

    qt_import_seconds = round(time.monotonic() - import_started, 3)

    app = QApplication.instance() or QApplication([info.APP_NAME])
    ctx = for_demo(large_rows=100)
    apply_theme(app, "dark")
    window = MainWindow(ctx, confirm=lambda *_: True)
    buttons = sorted(b.objectName() for b in window.buttons())
    platform_name = app.platformName()
    window.begin_quit()
    deadline = time.monotonic() + WINDOW_CLOSE_LIMIT
    while not window.finished and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    closed = window.finished
    window.deleteLater()
    app.processEvents()
    result: dict[str, object] = {"ok": closed, "qt_platform": platform_name, "buttons": buttons,
                                 "qt_import_seconds": qt_import_seconds}
    if not closed:
        result["error"] = "the window did not close in time"
    return result


def step_fetch(make_job: Callable[[], FetchJob]) -> dict[str, object]:
    job = make_job()
    result = job.run()
    return {
        "ok": True,
        "dataset_count": result.dataset_count,
        "bytes": result.bytes_received,
        "seconds": result.seconds,
        "url": job.url,
        "tls_verify": True,
        "ca_bundle": result.ca_bundle,
    }


def step_keychain(keychain: Keychain) -> dict[str, object]:
    """Store, read back and delete a random throwaway value.

    Informational: ``status`` is ok, unavailable, timed_out (the keychain did
    not answer within its limit, for example because it waits for a prompt
    on a machine with no user session) or error. After a time-out the run does
    not wait on the keychain again: clean-up runs on a thread nobody waits
    for, and a store that lands late is undone by the wrapper.
    """
    status = keychain.status()
    base: dict[str, object] = {"backend": status.name, "time_limit": keychain.time_limit}
    if status.timed_out:
        return {**base, "ok": False, "status": "timed_out", "operation": "status", "message": status.reason}
    if not status.usable:
        return {**base, "ok": False, "status": "unavailable", "message": status.reason}
    account = f"smoke-test-{secrets.token_hex(4)}"
    value = secrets.token_urlsafe(24)
    stored = False
    operation = "store"
    try:
        keychain.store(value, account)
        stored = True
        operation = "read"
        read_back = keychain.read(account)
        matched = read_back == value
        operation = "delete"
        deleted = keychain.delete(account)
        stored = False
        operation = "read after delete"
        gone = keychain.read(account) is None
    except KeychainTimedOut as exc:
        if stored:
            # Nobody waits for this: a keychain that does not answer must not
            # hold up the run, but the throwaway entry should not linger.
            threading.Thread(target=_quiet_delete, args=(keychain, account), daemon=True).start()
            stored = False
        return {**base, **_error(exc, value), "status": "timed_out", "operation": operation}
    except KeychainUnavailable as exc:
        return {**base, **_error(exc, value), "status": "unavailable", "operation": operation}
    except Exception as exc:  # noqa: BLE001
        return {**base, **_error(exc, value), "status": "error", "operation": operation}
    finally:
        if stored:
            try:
                keychain.delete(account)
            except Exception:  # noqa: BLE001
                pass
    ok = matched and deleted and gone
    return {
        **base,
        "ok": ok,
        "status": "ok" if ok else "error",
        "read_back_matched": matched,
        "deleted": deleted,
        "absent_after_delete": gone,
    }


def _quiet_delete(keychain: Keychain, account: str) -> None:
    try:
        keychain.delete(account)
    except Exception:  # noqa: BLE001
        pass


def step_export() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="cendat-gui-smoke-") as folder:
        target = Path(folder) / "export.csv"
        write_sample(target)
        text = target.read_text(encoding="utf-8")
        lines = text.splitlines()
        leftovers = [p.name for p in Path(folder).iterdir() if p.name != "export.csv"]
    ok = len(lines) == len(SAMPLE_ROWS) + 1 and not leftovers
    result: dict[str, object] = {"ok": ok, "bytes": len(text.encode("utf-8")), "rows": len(lines) - 1}
    if leftovers:
        result["leftover_files"] = leftovers
    return result


Trace = Callable[[str], None]


def stderr_tracer(stream=None) -> Trace:
    """Timestamped progress lines: wall clock, and seconds since this tracer began."""
    origin = time.monotonic()

    def trace(message: str) -> None:
        out = stream if stream is not None else sys.stderr
        try:
            out.write(f"[smoke {time.time():.3f} +{time.monotonic() - origin:6.2f}s] {message}\n")
            out.flush()
        except Exception:  # noqa: BLE001 - tracing must never break a run
            pass

    return trace


def run_smoke(
    report_path: str | os.PathLike[str],
    *,
    make_job: Callable[[], FetchJob] | None = None,
    keychain: Keychain | None = None,
    window_step: Callable[[], dict[str, object]] | None = None,
    trace: Trace | None = None,
) -> int:
    """Run the steps, write the report, return the exit status.

    Qt is imported only inside the real window step. The environment (which
    reports the Qt version if Qt is loaded) is collected after the steps.
    Each step records ``step_seconds``; ``written_at`` is the wall-clock time
    just before the report is written.
    """
    note = trace or (lambda message: None)
    started = time.monotonic()
    report: dict[str, object] = {"smoke": True}

    steps: dict[str, dict[str, object]] = {}
    plan: list[tuple[str, Callable[[], dict[str, object]]]] = [
        ("window", window_step or step_window),
        ("fetch", lambda: step_fetch(make_job or (lambda: FetchJob(time_limit=FETCH_TIME_LIMIT)))),
        ("keychain", lambda: step_keychain(keychain or Keychain())),
        ("export", step_export),
    ]
    for name, func in plan:
        note(f"step {name}: start")
        step_started = time.monotonic()
        try:
            result = func()
        except Exception as exc:  # noqa: BLE001
            result = {**_error(exc), "where": _where(exc)}
        result["step_seconds"] = round(time.monotonic() - step_started, 3)
        steps[name] = result
        note(f"step {name}: {'ok' if result.get('ok') else result.get('status') or result.get('error')}"
             f" in {result['step_seconds']:.2f} s")
    try:
        report.update(info.environment())
    except Exception as exc:  # noqa: BLE001
        report["environment_error"] = _error(exc)
    report["steps"] = steps
    passed = all(steps.get(name, {}).get("ok") is True for name in REQUIRED_STEPS)
    report["required_steps"] = list(REQUIRED_STEPS)
    report["passed"] = passed
    report["seconds"] = round(time.monotonic() - started, 3)
    report["written_at"] = round(time.time(), 3)

    path = Path(report_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    note(f"report written: {path.name} (passed: {passed})")
    return 0 if passed else 1


def _where(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return ""
    last = frames[-1]
    return f"{Path(last.filename).name}:{last.lineno}"
