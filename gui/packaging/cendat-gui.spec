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

a = Analysis(  # noqa: F821
    [str(Path(SPECPATH) / "entry.py")],  # noqa: F821
    pathex=[str(ROOT / "src")],
    hiddenimports=[],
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
