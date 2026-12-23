"""Entry point: ``cendat-gui`` / ``python -m cendat_gui`` / the packaged app.

* ``cendat-gui [FILE ...]``: the app. One process owns the data directory
  (the store's instance lock); a second launch hands its files to the first
  (:mod:`cendat_gui.handover`) and exits.
* ``--demo``: the app over the test kit's fake Census API, with a
  fabricated key, a keychain held in memory and a throwaway data directory
  (:mod:`cendat_gui.demo`). No network and no system keychain.
* ``--smoke REPORT_JSON``: the non-interactive checks of the build workflow
  (:mod:`cendat_gui.smoke`), unchanged in contract.

Nothing Qt is imported at module level here: the plain modules and the
smoke run must not pay for it.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import deque
from typing import Any

from . import APP_NAME, __version__

#: The interpreter's switch interval while the window runs. With engine work
#: on other threads a click is answered in 7 to 9 ms at 1 ms, against 22 to
#: 25 at the default 5 ms.
SWITCH_INTERVAL = 0.001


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
    parser.add_argument("--demo", action="store_true",
                        help="show the app on sample data from the test kit: no network, no keychain, a throwaway folder")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("files", nargs="*", help="query files to open")
    # Leave anything else (for example Qt's own -platform option) to Qt.
    args, _unknown = parser.parse_known_args(argv)
    args.files = [f for f in args.files if not f.startswith("-")]
    return args


def main(argv: list[str] | None = None) -> int:
    real_stderr = _ensure_streams()
    args = parse_args(argv)
    if args.smoke:
        run_smoke_process(args.smoke, real_stderr)
    return run_gui(args)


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


def install_excepthook(window: Any) -> Any:
    """A programming error in a slot is logged with its traceback and shown
    as a short line; the window keeps running. Returns the previous hook."""
    previous = sys.excepthook

    def hook(kind: Any, exc: BaseException, tb: Any) -> None:
        if issubclass(kind, (KeyboardInterrupt, SystemExit)):
            previous(kind, exc, tb)
            return
        try:
            window.report_unexpected(exc, "a slot")
        except Exception:  # noqa: BLE001 - the hook must not raise
            previous(kind, exc, tb)

    sys.excepthook = hook
    return previous


#: How long a second launch tries to reach the first (which may be starting).
HANDOVER_WAIT = 5.0


def hand_over(root: Any, files: list) -> bool:
    """Give ``files`` to the copy of the app that owns ``root``; it may be
    starting, so a few tries over :data:`HANDOVER_WAIT` seconds."""
    import time

    from . import handover

    deadline = time.monotonic() + HANDOVER_WAIT
    while True:
        if handover.send(root, files):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def run_gui(args: argparse.Namespace) -> int:
    sys.setswitchinterval(SWITCH_INTERVAL)
    from . import context as contexts
    from . import handover
    from .store.instance import InstanceLock
    from .store.paths import OVERRIDE_VARIABLE, Layout, data_dir

    lock = None
    listener = None
    files = [os.path.abspath(f) for f in args.files]
    if args.demo and not os.environ.get(OVERRIDE_VARIABLE):
        ctx = contexts.for_demo()  # a throwaway folder: no other copy can share it
    else:
        root = data_dir()
        layout = Layout(root).create()
        lock = InstanceLock(layout.lock_file)
        if not lock.acquire():
            # Another copy owns the data: hand it the files and leave, before
            # Qt is even loaded.
            hand_over(root, files)
            return 0
        ctx = contexts.for_demo(root=root) if args.demo else contexts.for_app(root)
        ctx.load_key()

    from PySide6.QtWidgets import QApplication

    from .shell.main_window import MainWindow
    from .theme.apply import apply_theme
    from .wakeup import Wakeup

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setQuitOnLastWindowClosed(False)
    apply_theme(app, ctx.settings.appearance)
    window = MainWindow(ctx, on_closed=app.quit)
    install_excepthook(window)
    if lock is not None:
        arrived: deque = deque()

        def open_arrived() -> None:
            paths = []
            while arrived:
                paths.extend(arrived.popleft())
            if paths:
                window.open_files(paths)

        wake = Wakeup(open_arrived, window)

        def received(paths: list) -> None:  # the listener's thread: queue and ask, nothing else
            arrived.append(list(paths))
            wake.request()

        try:
            listener = handover.Listener(ctx.root, received)
        except OSError:
            listener = None
    window.show()
    if files:
        window.open_files(files)
    try:
        return app.exec()
    finally:
        if listener is not None:
            listener.close()
        if not ctx.closed:
            ctx.close()
        if lock is not None:
            lock.release()


if __name__ == "__main__":
    sys.exit(main())
