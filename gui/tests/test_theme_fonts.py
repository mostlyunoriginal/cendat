"""The theme names no font family the running platform lacks, and applying
it says nothing on any platform."""

import re

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QtMsgType, qInstallMessageHandler  # noqa: E402
from PySide6.QtGui import QFontDatabase  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cendat_gui.shell.widgets import label  # noqa: E402
from cendat_gui.theme import tokens  # noqa: E402
from cendat_gui.theme.apply import apply_theme, fixed_family, stylesheet  # noqa: E402
from cendat_gui.theme.tokens import THEMES  # noqa: E402

from .windowkit import qapp  # noqa: E402, F401

FAMILY = re.compile(r"font-family\s*:\s*([^;}]+)")


def named_families(sheet):
    out = []
    for value in FAMILY.findall(sheet):
        out += [part.strip().strip("\"'") for part in value.split(",") if part.strip()]
    return out


@pytest.mark.parametrize("name", sorted(THEMES))
def test_every_family_the_style_sheet_names_is_one_this_machine_has(qapp, name):  # noqa: F811
    sheet = stylesheet(name, fixed_family())
    families = set(QFontDatabase.families())
    named = named_families(sheet)
    assert all(f in families for f in named), (named, sorted(families)[:20])
    assert len(set(named)) <= 1  # at most the fixed-width family; the interface font is the platform's


def test_a_family_the_machine_lacks_is_never_named(qapp):  # noqa: F811
    assert named_families(stylesheet("dark", None)) == []
    assert set(named_families(stylesheet("dark", 'Odd "Mono'))) == {"Odd Mono"}  # quoted safely when given
    assert not hasattr(tokens, "FONTS")  # the tokens name no family: the platform chooses


def test_applying_the_theme_and_showing_text_says_nothing(qapp):  # noqa: F811
    messages = []

    def handler(kind, _context, message):
        if kind in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg, QtMsgType.QtInfoMsg):
            messages.append(message)

    previous = qInstallMessageHandler(handler)
    try:
        for name in ("light", "dark"):
            apply_theme(qapp, name)
            shown = [label("Plain text"), label("B01001_001E", mono=True)]
            for widget in shown:
                widget.show()
                widget.adjustSize()
            QApplication.processEvents()
            for widget in shown:
                widget.close()
                widget.deleteLater()
            QApplication.processEvents()
    finally:
        qInstallMessageHandler(previous)
        apply_theme(qapp, "dark")
    assert messages == []
