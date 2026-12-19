"""Facts about the running app, for the window and the smoke report.

Nothing here imports Qt; ``qt_versions`` reports it only once it is loaded.
"""

from __future__ import annotations

import platform
import sys
from pathlib import Path

from . import APP_NAME, __version__
from .fetch import ca_bundle_path


def is_frozen() -> bool:
    """True when running from a PyInstaller build."""
    return bool(getattr(sys, "frozen", False)) and hasattr(sys, "_MEIPASS")


def python_version() -> str:
    return platform.python_version()


def platform_name() -> str:
    return f"{platform.system()} {platform.release()} ({platform.machine()})"


def qt_versions() -> dict[str, str]:
    """Versions of the loaded Qt. Never imports Qt itself: smoke runs and the
    plain modules must not pay for loading it."""
    if "PySide6" not in sys.modules:
        return {"pyside6": "not loaded", "qt": "not loaded"}
    try:
        import PySide6
        from PySide6 import QtCore
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {"pyside6": PySide6.__version__, "qt": QtCore.qVersion()}


def summary_line() -> str:
    qt = qt_versions()
    qt_text = f"Qt {qt.get('qt', '?')} / PySide6 {qt.get('pyside6', '?')}"
    build = "packaged" if is_frozen() else "from source"
    return (
        f"{APP_NAME} {__version__} ({build}) · Python {python_version()} · "
        f"{qt_text} · {platform_name()}"
    )


def environment() -> dict[str, object]:
    bundle = ca_bundle_path()
    return {
        "app": APP_NAME,
        "version": __version__,
        "python": python_version(),
        "qt": qt_versions(),
        "platform": platform_name(),
        "frozen": is_frozen(),
        "executable": sys.executable,
        "ca_bundle": {"path": bundle, "exists": Path(bundle).is_file()},
    }
