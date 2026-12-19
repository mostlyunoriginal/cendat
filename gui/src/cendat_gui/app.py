"""Entry point: ``cendat-gui`` / ``python -m cendat_gui`` / the packaged app."""

from __future__ import annotations

import argparse
import os
import sys

from . import APP_NAME, __version__


def _ensure_streams() -> bool:
    """Give a windowed build somewhere to print. Returns whether stderr is real.

    A windowed build on Windows has no console: stdout and stderr are None.
    """
    real_stderr = sys.stderr is not None
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115
    return real_stderr


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="cendat-gui", description=f"{APP_NAME} desktop app")
    parser.add_argument(
        "--smoke",
        metavar="REPORT_JSON",
        help="run the non-interactive checks without a window, write a JSON report and exit",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    # Leave anything else (for example Qt's own -platform option) to Qt.
    args, _unknown = parser.parse_known_args(argv)
    return args


def main(argv: list[str] | None = None) -> int:
    real_stderr = _ensure_streams()
    args = parse_args(argv)
    if args.smoke:
        run_smoke_process(args.smoke, real_stderr)
    return run_gui()


def run_smoke_process(report: str, real_stderr: bool) -> None:
    """Run the smoke checks and end the process; never returns.

    Progress lines go to stderr. A hang is bounded by a Watchdog: after
    HANG_LIMIT seconds it prints every thread's stack (to stderr, or to
    <report>.hang.txt when the build has no stderr) and exits with status
    WATCHDOG_EXIT. Once the report is written the process ends with os._exit,
    so no abandoned thread (a blocked read or keychain call) and no
    interpreter or Qt teardown can keep it alive.
    """
    from .smoke import HANG_LIMIT, run_smoke, stderr_tracer
    from .watchdog import Watchdog

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    hang_file = None
    if real_stderr:
        target = sys.stderr
    else:
        hang_file = open(f"{report}.hang.txt", "w", encoding="utf-8")  # noqa: SIM115
        target = hang_file
    watchdog = Watchdog(HANG_LIMIT, file=target).start()
    trace = stderr_tracer()
    trace(f"--smoke: start ({APP_NAME} {__version__}, watchdog {HANG_LIMIT:g} s)")
    try:
        code = run_smoke(report, trace=trace)
    except BaseException:  # noqa: BLE001 - report it, then still end the process
        import traceback

        traceback.print_exc()
        code = 2
    watchdog.stop()
    trace(f"--smoke: exiting with status {code}")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass
    if hang_file is not None:
        hang_file.close()
        try:
            if os.path.getsize(hang_file.name) == 0:
                os.remove(hang_file.name)
        except OSError:
            pass
    os._exit(code)


def run_gui() -> int:
    from PySide6.QtWidgets import QApplication

    from .window import MainWindow, apply_dark_theme

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    apply_dark_theme(app)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
