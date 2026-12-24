"""The app's two layers, and the theme as the only place for colours and
sizes.

Every module of the app is either plain (no Qt, directly or through
another module of the app) or Qt. The lists below are the rule: a new
module goes on one side, and this test fails until it does.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "cendat_gui"

PLAIN = (
    "cendat_gui",
    "cendat_gui.app",
    "cendat_gui.applog",
    "cendat_gui.context",
    "cendat_gui.controller",
    "cendat_gui.demo",
    "cendat_gui.draft",
    "cendat_gui.draft.change",
    "cendat_gui.draft.compile",
    "cendat_gui.draft.model",
    "cendat_gui.draft.place_names",
    "cendat_gui.draft.places",
    "cendat_gui.draft.reads",
    "cendat_gui.draft.suggest",
    "cendat_gui.draft.tabdraft",
    "cendat_gui.draft.words",
    "cendat_gui.errors",
    "cendat_gui.export",
    "cendat_gui.fetch",
    "cendat_gui.handover",
    "cendat_gui.info",
    "cendat_gui.jobs",
    "cendat_gui.keychain",
    "cendat_gui.limits",
    "cendat_gui.openfiles",
    "cendat_gui.rowindex",
    "cendat_gui.rowwindow",
    "cendat_gui.querytext",
    "cendat_gui.runlog",
    "cendat_gui.samples",
    "cendat_gui.smoke",
    "cendat_gui.tabs",
    "cendat_gui.watchdog",
    "cendat_gui.store",
    "cendat_gui.store.atomic",
    "cendat_gui.store.guard",
    "cendat_gui.store.instance",
    "cendat_gui.store.jsonfile",
    "cendat_gui.store.key",
    "cendat_gui.store.library",
    "cendat_gui.store.paths",
    "cendat_gui.store.querydoc",
    "cendat_gui.store.recents",
    "cendat_gui.store.session",
    "cendat_gui.store.settings",
    "cendat_gui.theme",
    "cendat_gui.theme.tokens",
)

QT = (
    "cendat_gui.__main__",
    "cendat_gui.wakeup",
    "cendat_gui.table_model",
    "cendat_gui.theme.apply",
    "cendat_gui.shell",
    "cendat_gui.shell.widgets",
    "cendat_gui.shell.home",
    "cendat_gui.shell.tab_page",
    "cendat_gui.shell.main_window",
    "cendat_gui.shell.dialogs",
    "cendat_gui.shell.dialogs.about",
    "cendat_gui.shell.dialogs.key_dialog",
    "cendat_gui.shell.dialogs.settings_dialog",
    "cendat_gui.results",
    "cendat_gui.results.progress",
    "cendat_gui.results.table_panel",
    "cendat_gui.results.log_panel",
    "cendat_gui.workbench",
    "cendat_gui.workbench.change_dialog",
    "cendat_gui.workbench.fields",
    "cendat_gui.workbench.query_pane",
)


def _modules():
    for path in sorted(SRC.rglob("*.py")):
        parts = list(path.relative_to(SRC.parent).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        yield ".".join(parts)


def test_every_module_is_on_one_side():
    found = set(_modules())
    listed = set(PLAIN) | set(QT)
    assert not set(PLAIN) & set(QT)
    assert found - listed == set(), "put these modules in PLAIN or QT"
    assert listed - found == set(), "these listed modules do not exist"


BLOCK_QT = r"""
import importlib, sys

class NoQt:
    def find_spec(self, name, path=None, target=None):
        if name == "PySide6" or name.startswith("PySide6."):
            raise ImportError("Qt is not allowed in a plain module: " + name)
        return None

sys.meta_path.insert(0, NoQt())
failed = []
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
    except ImportError as exc:
        failed.append(f"{name}: {exc}")
print("\n".join(failed))
sys.exit(1 if failed else 0)
"""


def test_plain_modules_import_without_qt():
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    done = subprocess.run([sys.executable, "-c", BLOCK_QT, *PLAIN], capture_output=True, text=True, env=env,
                          timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr


# --------------------------------------------------------------------------
# No colour or pixel size outside the theme
# --------------------------------------------------------------------------

#: Literal colours and pixel sizes, and calls that set a size, a margin or a
#: spacing from a number written in place.
PATTERNS = (
    re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b"),
    re.compile(r"\brgba?\("),
    re.compile(r"\bQColor\("),
    re.compile(r"\d+\s*px\b"),
    re.compile(r"Qt\.GlobalColor"),
    re.compile(r"\bsetStyleSheet\("),
    re.compile(r"\bsetFont\(|\bQFont\("),
    re.compile(r"\b(setFixed(Size|Width|Height)|setMinimum(Size|Width|Height)|setMaximum(Size|Width|Height)|resize|"
               r"setContentsMargins|setSpacing|setDefaultSectionSize)\(\s*[1-9]\d*\b"),
)

#: Files allowed to hold them: the theme itself. (``wakeup``, ``table_model``
#: and the store hold none.)
EXCEPTIONS = ("theme/tokens.py", "theme/apply.py")


@pytest.mark.parametrize("path", sorted(SRC.rglob("*.py")), ids=lambda p: p.relative_to(SRC).as_posix())
def test_no_colour_or_size_outside_the_theme(path):
    rel = path.relative_to(SRC).as_posix()
    if rel in EXCEPTIONS:
        return
    hits = scan(path.read_text(encoding="utf-8"), rel)
    assert not hits, "\n".join(hits)


#: A comment: a hash at the start or after a space, followed by a space.
COMMENT = re.compile(r"(?:^|\s)#(?:\s.*)?$")


def scan(text, rel="text"):
    hits = []
    for number, line in enumerate(text.splitlines(), 1):
        code = COMMENT.sub("", line)
        for pattern in PATTERNS:
            if pattern.search(code):
                hits.append(f"{rel}:{number}: {line.strip()}")
    return hits


def test_the_scan_finds_what_it_looks_for():
    samples = ('x = "#1a2b3c"', "w.setStyleSheet(s)", "w.setFixedWidth(120)", 'css = "width: 4px"',
               "c = QColor(1, 2, 3)", "layout.setContentsMargins(8, 0, 0, 0)")
    for sample in samples:
        assert scan(sample), sample
    assert not scan("layout.setContentsMargins(0, 0, 0, 0)  # none")
    assert not scan("w.setFixedWidth(METRICS['x'])")


# --------------------------------------------------------------------------
# Text from outside is plain text
# --------------------------------------------------------------------------

#: Each rule: a pattern that may appear only in the files listed beside it.
#: Labels are made by ``shell.widgets.label`` (plain text, no links);
#: tooltips go through ``plain_tip``; rich text and links appear only in the
#: key dialog's link, built from the app's own constant; a message box sets
#: plain text before its text.
TEXT_RULES = (
    (re.compile(r"\bQLabel\("), ("shell/widgets.py",)),
    (re.compile(r"\.set(Tab)?ToolTip\((?!plain_tip\()(?!index, plain_tip\()"), ()),
    (re.compile(r"RichText"), ("shell/dialogs/key_dialog.py",)),
    (re.compile(r"setOpenExternalLinks\(True\)|setOpenLinks\(True\)"), ()),
    (re.compile(r"LinksAccessibleBy"), ("shell/dialogs/key_dialog.py",)),
    (re.compile(r"\bQMessageBox\("), ("shell/main_window.py",)),
    (re.compile(r"\bQTextBrowser\b|\bQTextEdit\b"), ()),
)


@pytest.mark.parametrize("path", sorted(SRC.rglob("*.py")), ids=lambda p: p.relative_to(SRC).as_posix())
def test_text_from_outside_is_shown_as_plain_text(path):
    rel = path.relative_to(SRC).as_posix()
    hits = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        code = COMMENT.sub("", line)
        for pattern, allowed in TEXT_RULES:
            if pattern.search(code) and rel not in allowed:
                hits.append(f"{rel}:{number}: {line.strip()}")
    assert not hits, "\n".join(hits)


def test_the_text_scan_finds_what_it_looks_for():
    for sample in ("w = QLabel(text)", "w.setToolTip(name)", "t.setTabToolTip(index, name)",
                   "w.setOpenExternalLinks(True)", "w.setTextFormat(Qt.TextFormat.RichText)"):
        assert any(p.search(sample) for p, _ in TEXT_RULES), sample
    for sample in ("w.setToolTip(plain_tip(name))", "t.setTabToolTip(index, plain_tip(name))"):
        assert not any(p.search(sample) for p, _ in TEXT_RULES), sample


# --------------------------------------------------------------------------
# Only the Qt the app uses
# --------------------------------------------------------------------------

ALLOWED_QT = {"QtCore", "QtGui", "QtWidgets", "QtSvg"}
QT_IMPORT = re.compile(r"\bPySide6\.(Qt[A-Za-z0-9]+)|from PySide6 import ([A-Za-z0-9_, ]+)")


def test_the_app_imports_only_qtcore_qtgui_qtwidgets_and_qtsvg():
    roots = [SRC, SRC.parents[1] / "tools", SRC.parents[1] / "packaging"]
    used = {}
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            for match in QT_IMPORT.finditer(path.read_text(encoding="utf-8")):
                names = [match.group(1)] if match.group(1) else [n.strip() for n in match.group(2).split(",")]
                for name in names:
                    if name.startswith("Qt"):
                        used.setdefault(name, set()).add(path.name)
    extra = {name: files for name, files in used.items() if name not in ALLOWED_QT}
    assert not extra, extra
