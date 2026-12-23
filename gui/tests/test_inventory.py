"""The bundle inventory, on made-up bundle folders."""

import importlib.util
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "packaging" / "inventory.py"
spec = importlib.util.spec_from_file_location("bundle_inventory", PATH)
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)


def _tree(root, files):
    for name in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    return root


ALLOWED = (
    "cendat/_internal/PySide6/QtCore.abi3.so",
    "cendat/_internal/PySide6/QtWidgets.pyd",
    "cendat/_internal/PySide6/Qt/lib/libQt6Core.so.6",
    "cendat/_internal/PySide6/Qt6Gui.dll",
    "cendat/_internal/PySide6/Qt/lib/QtWidgets.framework/Versions/A/QtWidgets",
    "cendat/_internal/PySide6/Qt/plugins/platforms/libqxcb.so",
    "cendat/_internal/PySide6/plugins/styles/qmodernwindowsstyle.dll",
    "cendat/_internal/libX11.so.6",
)


def test_an_allowed_bundle_passes_and_is_listed(tmp_path, capsys):
    root = _tree(tmp_path / "ok", ALLOWED)
    out = tmp_path / "listing.txt"
    assert inventory.main([str(root), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "QtCore  [imported by the app]" in text and "Widgets  [QtWidgets]" in text
    assert "platforms/libqxcb" in text and "libX11.so.6" in text and text.rstrip().endswith("Result: ok")


def test_an_unexpected_module_library_or_plugin_fails_by_name(tmp_path):
    root = _tree(tmp_path / "odd", ALLOWED + (
        "cendat/_internal/PySide6/QtQuick.abi3.so",
        "cendat/_internal/PySide6/Qt/lib/libQt6Sql.so.6",
        "cendat/_internal/PySide6/Qt/plugins/sqldrivers/libqsqlite.so",
    ))
    found = inventory.inventory(root)
    assert inventory.problems(found) == [
        "Qt module not on the allowlist: QtQuick",
        "Qt library not on the allowlist: Sql",
        "Qt plugin kind not on the allowlist: sqldrivers/libqsqlite",
    ]
    assert inventory.main([str(root)]) == 1


def test_a_gpl_only_module_fails_even_where_its_kind_is_allowed(tmp_path):
    root = _tree(tmp_path / "gpl", ALLOWED + (
        "cendat/_internal/PySide6/QtGraphs.abi3.so",
        "cendat/_internal/PySide6/Qt/lib/libQt6VirtualKeyboard.so.6",
        "cendat/_internal/PySide6/Qt/plugins/platforminputcontexts/libqtvirtualkeyboardplugin.so",
        "cendat/_internal/PySide6/Qt/lib/QtMqtt.framework/Versions/A/QtMqtt",
    ))
    failures = inventory.problems(inventory.inventory(root))
    assert failures == [
        "GPL-only Qt module: QtGraphs",
        "GPL-only Qt library: Mqtt",
        "GPL-only Qt library: VirtualKeyboard",
        "GPL-only Qt plugin: platforminputcontexts/libqtvirtualkeyboardplugin",
    ]
