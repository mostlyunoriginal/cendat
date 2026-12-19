"""Entry point: ``cendat-gui`` / ``python -m cendat_gui`` / the packaged app."""

from __future__ import annotations

import argparse
import os
import sys

from . import APP_NAME, __version__


def _ensure_streams() -> None:
    # A windowed build on Windows has no console: stdout and stderr are None.
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115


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
    _ensure_streams()
    args = parse_args(argv)
    if args.smoke:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from .smoke import run_smoke

        return run_smoke(args.smoke)
    return run_gui()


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
