# PyInstaller spec for the cendat desktop app. Run through build.py, which
# passes the output folders; running `pyinstaller cendat-gui.spec` also works.
#
# One-folder build everywhere (start-up is faster than one-file, and nothing
# is unpacked to a temporary folder at launch); on macOS the folder is wrapped
# in a .app bundle. keyring's backends and certifi's CA bundle are collected
# by the hooks that ship with PyInstaller and pyinstaller-hooks-contrib.

import re
import sys
from pathlib import Path

ROOT = Path(SPECPATH).parent  # noqa: F821 - defined by PyInstaller
VERSION = re.search(
    r'^__version__ = "([^"]+)"',
    (ROOT / "src" / "cendat_gui" / "__init__.py").read_text(encoding="utf-8"),
    re.M,
).group(1)
NAME = "cendat"
MACOS_MINIMUM = "15.0"  # keep in step with MACOSX_DEPLOYMENT_TARGET in build.py

# The engine (the cendat package) is a dependency of the app, installed into
# the build environment from the repository by `uv sync`; its sources are
# also put on the analysis path so the build finds them however the editable
# install is wired. The test kit (cendat.testing) is bundled with it: the
# app's --demo mode and the smoke run's window step use it.
ENGINE_SRC = ROOT.parent / "src"
LICENCES = ROOT / "src" / "cendat_gui" / "licenses"

a = Analysis(  # noqa: F821
    [str(Path(SPECPATH) / "entry.py")],  # noqa: F821
    pathex=[str(ROOT / "src"), str(ENGINE_SRC)],
    hiddenimports=[],
    datas=[(str(path), "cendat_gui/licenses") for path in sorted(LICENCES.glob("*.txt"))],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=NAME,
    console=False,  # a windowed app: no console window on Windows
    disable_windowed_traceback=False,
    argv_emulation=False,  # argv is passed through unchanged, so --smoke works
    upx=False,  # UPX breaks Qt libraries and upsets virus scanners
    codesign_identity=None,  # ad-hoc and real signing happen in build.py
    entitlements_file=None,
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    upx=False,
    name=NAME,
)

if sys.platform == "darwin":
    app = BUNDLE(  # noqa: F821
        coll,
        name=f"{NAME}.app",
        bundle_identifier="io.github.mostlyunoriginal.cendat",
        version=VERSION,
        info_plist={
            "CFBundleName": NAME,
            "CFBundleDisplayName": NAME,
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "LSMinimumSystemVersion": MACOS_MINIMUM,
            "NSHighResolutionCapable": True,
            "NSRequiresAquaSystemAppearance": False,
        },
    )
