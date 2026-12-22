"""Where the app keeps its files. No Qt imports.

* Windows: ``%LOCALAPPDATA%\\cendat`` (the machine's own profile, not the
  roaming one: working archives can be large);
* macOS: ``~/Library/Application Support/cendat``;
* elsewhere: ``$XDG_DATA_HOME/cendat``, or ``~/.local/share/cendat`` when
  that is unset or not an absolute path (as the XDG specification says).

Always overridable: an explicit ``override`` wins, then the environment
variable :data:`OVERRIDE_VARIABLE`. Tests pass a temporary folder and never
reach the real one. The layout under the data directory is fixed here so
every module names the same files.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

APP_FOLDER = "cendat"
OVERRIDE_VARIABLE = "CENDAT_GUI_DATA_DIR"


def data_dir(override: str | os.PathLike | None = None, *, environ: Mapping[str, str] | None = None,
             platform: str | None = None, home: str | os.PathLike | None = None) -> Path:
    """The app's data directory (not created here)."""
    if override is not None:
        return Path(override)
    env = os.environ if environ is None else environ
    forced = env.get(OVERRIDE_VARIABLE)
    if forced:
        return Path(forced)
    platform = sys.platform if platform is None else platform
    home_path = Path(home) if home is not None else Path.home()
    if platform.startswith("win"):
        local = env.get("LOCALAPPDATA")
        base = Path(local) if local and Path(local).is_absolute() else home_path / "AppData" / "Local"
        return base / APP_FOLDER
    if platform == "darwin":
        return home_path / "Library" / "Application Support" / APP_FOLDER
    xdg = env.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else home_path / ".local" / "share"
    return base / APP_FOLDER


@dataclass(frozen=True)
class Layout:
    """The files under one data directory."""

    root: Path

    @property
    def session_file(self) -> Path:
        return self.root / "session.json"

    @property
    def session_dir(self) -> Path:
        return self.root / "session"

    @property
    def library_dir(self) -> Path:
        return self.root / "library"

    @property
    def recents_file(self) -> Path:
        return self.root / "recents.json"

    @property
    def settings_file(self) -> Path:
        return self.root / "settings.json"

    @property
    def lock_file(self) -> Path:
        return self.root / "instance.lock"

    def create(self) -> Layout:
        self.root.mkdir(parents=True, exist_ok=True)
        self.session_dir.mkdir(exist_ok=True)
        return self
