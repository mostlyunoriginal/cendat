"""Inventory a built bundle: what Qt it carries, against an allowlist.

Usage (after the build stage):

    python packaging/inventory.py BUNDLE_FOLDER [--out LISTING.txt]

It walks the folder and lists every Qt module of Qt for Python (``QtX``
extension modules), every Qt library (``libQt6X.so``, ``Qt6X.dll``,
``QtX.framework``), every Qt plugin (by kind and name), every other shared
library, and the bundle's top-level data folders. It then checks the Qt
modules, libraries and plugin kinds against the allowlists below, each
entry with the reason it is there, and fails (exit status 1, naming them)
on anything not listed, and on anything from Qt's GPL-only modules, whatever
the allowlist says. The listing is printed and, with ``--out``, written to
a file (the build workflow keeps it with the artifacts).

The allowlist started from the Linux build; the macOS and Windows entries
are those systems' platform and style plugins and what they link. A new
entry needs a reason.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

#: Qt for Python modules the bundle may hold, and why.
MODULES = {
    "QtCore": "imported by the app",
    "QtGui": "imported by the app",
    "QtWidgets": "imported by the app",
    "QtSvg": "allowed for the app's icons (SVG)",
    "QtNetwork": "collected by PyInstaller's Qt hooks with the TLS and network-information plugins",
    "QtDBus": "Linux: the platform integration talks to the session over D-Bus",
}

#: Qt libraries the bundle may hold (the name without Qt6 or the platform's
#: prefix and suffix), and why.
LIBRARIES = {
    "Core": "QtCore",
    "Gui": "QtGui",
    "Widgets": "QtWidgets",
    "Svg": "QtSvg, and the SVG image-format and icon plugins",
    "Network": "QtNetwork",
    "DBus": "QtDBus (Linux)",
    "OpenGL": "QtGui's OpenGL support, linked by the platform plugins",
    "XcbQpa": "Linux: the X11 platform plugin",
    "WaylandClient": "Linux: the Wayland platform plugin",
    "WlShellIntegration": "Linux: the Wayland platform plugin's shell integration",
    "EglFSDeviceIntegration": "Linux: the EGLFS platform plugin",
    "EglFsKmsSupport": "Linux: the EGLFS platform plugin (KMS)",
    "EglFsKmsGbmSupport": "Linux: the EGLFS platform plugin (KMS, GBM)",
    "PrintSupport": "macOS: linked by the Cocoa platform plugin",
}

#: Kinds of Qt plugin the bundle may hold, and why.
PLUGIN_KINDS = {
    "platforms": "the platform integration (cocoa, windows, xcb, wayland, offscreen for smoke runs…)",
    "platformthemes": "the system's look and dialogs (Linux portals and GTK)",
    "platforminputcontexts": "keyboard input methods (Linux)",
    "styles": "the system's widget style (macOS, Windows)",
    "imageformats": "image formats QtGui reads (icons, SVG)",
    "iconengines": "SVG icons",
    "generic": "Linux input devices",
    "xcbglintegrations": "Linux: OpenGL under X11",
    "egldeviceintegrations": "Linux: EGLFS devices",
    "wayland-decoration-client": "Linux: Wayland window decorations",
    "wayland-graphics-integration-client": "Linux: Wayland graphics",
    "wayland-shell-integration": "Linux: Wayland shells",
    "tls": "QtNetwork's TLS back ends (collected with QtNetwork)",
    "networkinformation": "QtNetwork's network status back ends (collected with QtNetwork)",
    "permissions": "macOS: the system's permission prompts",
}

#: Qt modules available to open-source users under the GPL only: never in
#: the bundle, whatever the lists above say (names compared without "Qt",
#: "Qt6", case or separators).
GPL_ONLY = (
    "Graphs", "VirtualKeyboard", "Quick3D", "Quick3DPhysics", "NetworkAuth", "HttpServer", "Lottie",
    "QuickTimeline", "WaylandCompositor", "CanvasPainter", "Coap", "Grpc", "Mqtt", "QmlCompiler",
)

_MODULE = re.compile(r"^(Qt[A-Za-z0-9]+)\.(abi3\.so|pyd|abi3\.pyd|so|cpython-[^.]+\.so)$")
_LIB = re.compile(r"^(?:lib)?Qt6([A-Za-z0-9]+?)(?:\.so(?:\.[0-9]+)*|\.dll|\.[0-9.]*dylib|\.dylib)$")
_FRAMEWORK = re.compile(r"^Qt([A-Za-z0-9]+)\.framework$")
_SHARED = re.compile(r"\.(so(\.[0-9]+)*|dll|dylib)$")


def _key(name: str) -> str:
    name = re.sub(r"^(lib)?(qt6|qt)", "", name.lower())
    return re.sub(r"[^a-z0-9]", "", name)


def _gpl(name: str) -> str | None:
    key = _key(name)
    for module in GPL_ONLY:
        token = _key(module)
        if key == token or key.startswith(token) or token in key:
            return module
    return None


def inventory(folder: Path) -> dict:
    """What the bundle holds: modules, libraries, plugins (kind/name),
    other shared libraries, top-level data folders."""
    found: dict = {"modules": set(), "libraries": set(), "plugins": set(), "shared": set(), "folders": set()}
    for path in folder.rglob("*"):
        name = path.name
        if path.is_dir():
            match = _FRAMEWORK.match(name)
            if match:
                found["libraries"].add(match.group(1))
            continue
        parts = path.parts
        if "plugins" in parts:
            i = len(parts) - 1 - parts[::-1].index("plugins")  # the innermost plugins folder
            if len(parts) > i + 2:  # plugins/<kind>/.../<file>
                found["plugins"].add(f"{parts[i + 1]}/{_SHARED.sub('', name)}")
                continue
        match = _MODULE.match(name)
        if match and "PySide6" in parts:
            found["modules"].add(match.group(1))
            continue
        match = _LIB.match(name)
        if match:
            found["libraries"].add(match.group(1))
            continue
        if _SHARED.search(name):
            found["shared"].add(name)
    for internal in folder.rglob("_internal"):
        if internal.is_dir():
            found["folders"].update(p.name for p in internal.iterdir() if p.is_dir())
    return found


def problems(found: dict) -> list:
    out = []
    for module in sorted(found["modules"]):
        if _gpl(module):
            out.append(f"GPL-only Qt module: {module}")
        elif module not in MODULES:
            out.append(f"Qt module not on the allowlist: {module}")
    for library in sorted(found["libraries"]):
        if _gpl(library):
            out.append(f"GPL-only Qt library: {library}")
        elif library not in LIBRARIES:
            out.append(f"Qt library not on the allowlist: {library}")
    for plugin in sorted(found["plugins"]):
        kind, _, name = plugin.partition("/")
        if _gpl(name) or _gpl(kind):
            out.append(f"GPL-only Qt plugin: {plugin}")
        elif kind not in PLUGIN_KINDS:
            out.append(f"Qt plugin kind not on the allowlist: {plugin}")
    return out


def listing(found: dict, failures: list) -> str:
    lines = []
    for title, key, reasons in (("Qt modules", "modules", MODULES), ("Qt libraries", "libraries", LIBRARIES)):
        lines.append(f"{title} ({len(found[key])}):")
        lines += [f"  {name}  [{reasons.get(name, 'NOT ON THE ALLOWLIST')}]" for name in sorted(found[key])]
    lines.append(f"Qt plugins ({len(found['plugins'])}):")
    lines += [f"  {p}  [{PLUGIN_KINDS.get(p.partition('/')[0], 'NOT ON THE ALLOWLIST')}]" for p in sorted(found["plugins"])]
    lines.append(f"Other shared libraries ({len(found['shared'])}):")
    lines += [f"  {name}" for name in sorted(found["shared"])]
    lines.append(f"Bundled folders ({len(found['folders'])}):")
    lines += [f"  {name}" for name in sorted(found["folders"])]
    lines.append("")
    lines.append("Result: " + ("FAILED" if failures else "ok"))
    lines += [f"  {f}" for f in failures]
    return "\n".join(lines) + "\n"


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", help="the built bundle (or the build's output folder)")
    parser.add_argument("--out", help="also write the listing to this file")
    args = parser.parse_args(argv)
    folder = Path(args.folder)
    if not folder.is_dir():
        print(f"[inventory] no folder at {folder}", file=sys.stderr)
        return 2
    found = inventory(folder)
    failures = problems(found)
    text = listing(found, failures)
    print(text, end="")
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
