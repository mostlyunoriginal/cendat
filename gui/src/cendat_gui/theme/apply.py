"""The theme applied to the application: a palette and one style sheet,
built from :mod:`cendat_gui.theme.tokens`. Qt.

Widgets carry object names and properties (``role``, ``notice``, ``badge``,
``card``, ``muted``…); this style sheet is the only place they get colours,
sizes and fonts. :func:`apply_theme` sets both on the application, so
switching the theme at run time restyles every open window and dialog.
"follow the system" reads the system's colour scheme and follows it when it
changes.
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

from .tokens import METRICS, THEMES, resolve


def system_is_dark() -> Optional[bool]:
    app = QGuiApplication.instance()
    if app is None:
        return None
    try:
        scheme = app.styleHints().colorScheme()
    except AttributeError:  # an older Qt
        return None
    if scheme == Qt.ColorScheme.Dark:
        return True
    if scheme == Qt.ColorScheme.Light:
        return False
    return None


def palette(name: str) -> QPalette:
    t = THEMES[name]
    c = {k: QColor(v) for k, v in t.items()}
    p = QPalette()
    roles = QPalette.ColorRole
    for role, key in (
        (roles.Window, "deep"),
        (roles.WindowText, "ink"),
        (roles.Base, "surface"),
        (roles.AlternateBase, "zebra"),
        (roles.ToolTipBase, "surface"),
        (roles.ToolTipText, "ink"),
        (roles.Text, "ink"),
        (roles.Button, "surface"),
        (roles.ButtonText, "ink"),
        (roles.Highlight, "tint"),
        (roles.HighlightedText, "ink"),
        (roles.PlaceholderText, "muted"),
        (roles.Link, "accent"),
        (roles.Mid, "line"),
        (roles.Dark, "chrome"),
        (roles.Light, "soft"),
    ):
        p.setColor(role, c[key])
    for role in (roles.Text, roles.ButtonText, roles.WindowText):
        p.setColor(QPalette.ColorGroup.Disabled, role, c["muted"])
    return p


def indicator_palette(name: str) -> QPalette:
    """The palette of check boxes and radio buttons: the theme's, with the
    window colour the style draws their indicators' ring from set to the
    theme's ``ring``, so that an unticked one shows its ring."""
    p = palette(name)
    p.setColor(QPalette.ColorRole.Window, QColor(THEMES[name]["ring"]))
    return p


def fixed_family() -> Optional[str]:
    """The platform's fixed-width family, when this machine has it: the
    system's fixed font, else the first fixed-pitch family the font
    database lists, else None (the style sheet then names no family for
    fixed-width text). Called with the application made."""
    listed = QFontDatabase.families()
    families = set(listed)
    system = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()
    if system in families:
        return system
    # The system's fixed font can be a private family the database does not
    # list (macOS names its own with a leading dot): a fixed-width family
    # this machine lists instead.
    return next((f for f in listed if not f.startswith(".") and QFontDatabase.isFixedPitch(f)), None)


def _family_rule(family: Optional[str]) -> str:
    if not family:
        return ""
    return 'font-family: "' + family.replace("\\", "").replace('"', "") + '";'


def stylesheet(name: str, mono: Optional[str] = None) -> str:
    """The style sheet of theme ``name``. It names no interface font: the
    application's font is the platform's own. ``mono`` is the fixed-width
    family (:func:`fixed_family`), or None for none named."""
    t = THEMES[name]
    m = METRICS
    fixed = _family_rule(mono)
    return f"""
* {{ font-size: {m["size"]}px; }}
QWidget {{ color: {t["ink"]}; }}
QMainWindow, QWidget#central {{ background: {t["deep"]}; }}
QDialog {{ background: {t["surface"]}; border: 1px solid {t["edge"]}; }}
QToolTip {{ background: {t["surface"]}; color: {t["ink"]}; border: 1px solid {t["line"]}; }}

/* buttons */
QPushButton, QToolButton {{
  background: {t["surface"]}; color: {t["ink"]}; border: 1px solid {t["line"]};
  border-radius: {m["radius"]}px; min-height: {m["ctrl"] - 10}px; padding: 4px 10px;
}}
QPushButton:hover, QToolButton:hover {{ background: {t["hover"]}; border-color: {t["edge"]}; }}
QPushButton:disabled, QToolButton:disabled {{ color: {t["muted"]}; border-color: {t["line"]}; background: {t["soft"]}; }}
QPushButton[role="primary"] {{ background: {t["accent"]}; color: {t["on"]}; border-color: {t["accent"]}; font-weight: 600; }}
QPushButton[role="primary"]:hover {{ background: {t["strong"]}; }}
QPushButton[role="primary"]:disabled {{ background: {t["soft"]}; color: {t["muted"]}; border-color: {t["line"]}; }}
QPushButton[role="danger"] {{ background: {t["badtint"]}; color: {t["bad"]}; border-color: {t["badtint"]}; font-weight: 600; }}
QPushButton[role="plain"], QToolButton[role="plain"] {{ background: transparent; border-color: transparent; }}
QPushButton[role="plain"]:hover, QToolButton[role="plain"]:hover {{ background: {t["hover"]}; }}
QPushButton[role="link"] {{ background: transparent; border-color: transparent; color: {t["accent"]}; font-weight: 600; padding: 2px 4px; }}
QPushButton[role="link"]:disabled {{ color: {t["muted"]}; font-weight: 400; }}
QPushButton[role="item"] {{
  background: transparent; border: none; border-bottom: 1px solid {t["line"]}; border-radius: 0;
  text-align: left; padding: 9px 14px;
}}
QPushButton[role="item"]:hover {{ background: {t["hover"]}; }}
QPushButton[role="mode"] {{
  background: {t["surface"]}; border: 1px solid {t["line"]}; border-radius: {m["card_radius"]}px;
  text-align: left; padding: 0;
}}
QPushButton[role="mode"]:hover {{ border-color: {t["accent"]}; }}
QPushButton[role="mode"]:disabled {{ color: {t["muted"]}; background: {t["surface"]}; border-color: {t["line"]}; }}
QPushButton[role="strip"] {{
  background: transparent; border: none; border-bottom: 2px solid transparent; border-radius: 0;
  color: {t["muted"]}; padding: 0 9px; min-height: {m["ctrl"]}px;
}}
QPushButton[role="strip"]:checked {{ color: {t["accent"]}; border-bottom-color: {t["accent"]}; font-weight: 600; }}

/* fields */
QLineEdit, QPlainTextEdit, QComboBox {{
  background: {t["field"]}; color: {t["ink"]}; border: 1px solid {t["line"]};
  border-radius: {m["radius"]}px; min-height: {m["ctrl"] - 10}px; padding: 3px 8px;
  selection-background-color: {t["tint"]}; selection-color: {t["ink"]};
}}
QLineEdit:focus, QPlainTextEdit:focus {{ border-color: {t["accent"]}; }}
QLineEdit[readOnly="true"] {{ background: {t["field"]}; color: {t["ink"]}; }}
QRadioButton, QCheckBox {{ spacing: 8px; }}

/* window parts */
QWidget#tabstrip {{ background: {t["deep"]}; border-bottom: 1px solid {t["line"]}; }}
QTabBar {{ background: transparent; }}
QTabBar::tab {{
  background: transparent; color: {t["muted"]}; border: 1px solid transparent; border-bottom: none;
  border-top-left-radius: 6px; border-top-right-radius: 6px;
  min-width: {m["tab_min"]}px; max-width: {m["tab_max"]}px; padding: 6px 8px 6px 11px; margin-right: 2px;
}}
QTabBar::tab:hover {{ background: {t["hover"]}; }}
QTabBar::tab:selected {{
  background: {t["surface"]}; color: {t["ink"]}; border-color: {t["line"]}; border-top: 2px solid {t["accent"]};
}}
QWidget#toolbar {{ background: {t["chrome"]}; border-bottom: 1px solid {t["line"]}; }}
QWidget#footer {{ background: {t["chrome"]}; border-top: 1px solid {t["line"]}; }}
QWidget#footer QLabel {{ color: {t["muted"]}; font-size: {m["tiny"]}px; }}
QLabel#appName {{ font-weight: 650; }}

/* badges */
QLabel[badge] {{ font-size: {m["tiny"]}px; font-weight: 600; padding: 1px 6px; border-radius: 4px; }}
QLabel[badge="idle"] {{ background: {t["soft"]}; color: {t["muted"]}; }}
QLabel[badge="running"] {{ background: {t["tint"]}; color: {t["accent"]}; }}
QLabel[badge="complete"] {{ background: {t["tint"]}; color: {t["good"]}; }}
QLabel[badge="incomplete"], QLabel[badge="cancelled"], QLabel[badge="interrupted"] {{ background: {t["warning"]}; color: {t["warn"]}; }}
QLabel[badge="failed"] {{ background: {t["badtint"]}; color: {t["bad"]}; }}

/* text */
QLabel[muted="true"] {{ color: {t["muted"]}; }}
QLabel[eyebrow="true"] {{ color: {t["muted"]}; font-size: {m["tiny"]}px; font-weight: 650; letter-spacing: 1px; }}
QLabel[heading="1"] {{ font-size: {m["h1"]}px; font-weight: 650; }}
QLabel[heading="2"] {{ font-size: {m["h2"]}px; font-weight: 630; }}
QLabel[heading="3"] {{ font-size: {m["h3"]}px; font-weight: 620; }}
QLabel[mono="true"] {{ {fixed} font-size: {m["small"]}px; color: {t["mono"]}; }}
QLabel[small="true"] {{ font-size: {m["small"]}px; }}

/* cards and panels */
QFrame[card="true"] {{ background: {t["surface"]}; border: 1px solid {t["line"]}; border-radius: {m["card_radius"]}px; }}
QFrame[card="true"] QLabel {{ background: transparent; }}
QWidget#cardHead {{ background: {t["soft"]}; border-bottom: 1px solid {t["line"]};
  border-top-left-radius: {m["card_radius"]}px; border-top-right-radius: {m["card_radius"]}px; }}
QWidget#home, QScrollArea#homeScroll, QWidget#homeInner {{ background: {t["deep"]}; }}
QWidget#queryPane {{ background: {t["panel"]}; border-right: 1px solid {t["line"]}; }}
QWidget#panelHead {{ background: {t["soft"]}; border-bottom: 1px solid {t["line"]}; }}
QWidget#results {{ background: {t["surface"]}; }}
QWidget#resultsStrip {{ background: {t["chrome"]}; border-bottom: 1px solid {t["line"]}; }}
QWidget#progressBox {{ background: {t["surface"]}; border-bottom: 1px solid {t["line"]}; }}
QWidget#emptyResults {{ background: {t["surface"]}; }}
QSplitter::handle {{ background: {t["deep"]}; }}
QScrollArea#settingsScroll, QWidget#settingsInner {{ background: {t["surface"]}; }}
QScrollArea {{ border: none; }}

/* notices */
QFrame[notice] {{ border-bottom: 1px solid {t["line"]}; padding: 7px 12px; }}
QFrame[notice="info"] {{ background: {t["soft"]}; }}
QFrame[notice="info"] QLabel {{ color: {t["ink"]}; background: transparent; }}
QFrame[notice="warn"] {{ background: {t["warning"]}; }}
QFrame[notice="warn"] QLabel {{ color: {t["warn"]}; background: transparent; }}
QFrame[notice="bad"] {{ background: {t["badtint"]}; }}
QFrame[notice="bad"] QLabel {{ color: {t["bad"]}; background: transparent; }}
QFrame[notice] QPushButton {{ background: transparent; color: {t["ink"]}; border-color: {t["edge"]}; }}

/* progress */
QProgressBar {{ background: {t["line"]}; border: none; border-radius: 3px; max-height: {m["progress_height"]}px; }}
QProgressBar::chunk {{ background: {t["accent"]}; border-radius: 3px; }}

/* table */
QTableView {{
  background: {t["surface"]}; alternate-background-color: {t["zebra"]}; gridline-color: {t["line"]};
  border: none; selection-background-color: {t["tint"]}; selection-color: {t["ink"]}; font-size: {m["small"]}px;
}}
QHeaderView::section {{
  background: {t["soft"]}; color: {t["ink"]}; border: none; border-right: 1px solid {t["line"]};
  border-bottom: 1px solid {t["line"]}; padding: 4px 9px; font-size: {m["small"]}px;
}}
QHeaderView {{ background: {t["soft"]}; }}
QTableCornerButton::section {{ background: {t["soft"]}; border: none; }}
QListWidget#log {{ background: {t["surface"]}; border: none; {fixed} font-size: {m["small"]}px; }}
QListWidget#log::item {{ padding: 3px 8px; border-bottom: 1px solid {t["line"]}; }}

/* the query pane: five fields, their chips and suggestions, the plan foot */
QWidget#queryFields, QWidget#queryFieldsInner, QScrollArea#queryScroll {{ background: {t["panel"]}; }}
QFrame[qf="true"] {{ background: {t["panel"]}; border-bottom: 1px solid {t["line"]}; }}
QLabel[qfh="true"] {{ font-size: {m["small"] + 1}px; font-weight: 650; }}
QFrame[qf="true"][state="unset"] QLabel[qfh="true"] {{ color: {t["muted"]}; }}
QLabel[issue="true"] {{ color: {t["bad"]}; font-size: {m["small"]}px; }}
QLabel[need="quiet"] {{ color: {t["muted"]}; font-size: {m["small"]}px; }}
QLabel[need="urgent"] {{ color: {t["warn"]}; font-size: {m["small"]}px; }}
QFrame#qchip {{
  background: {t["tint"]}; border: 1px solid {t["accent"]}; border-radius: {m["chip_radius"]}px;
  min-height: {m["chip_height"] - 2}px;
}}
QFrame#qchip[kind="variable"] {{ border-style: dashed; }}
QFrame#qchip[kind="bad"] {{ background: {t["badtint"]}; border-color: {t["bad"]}; }}
QFrame#qchip QLabel {{ background: transparent; font-size: {m["small"]}px; }}
QFrame#qchip QLabel[mono="true"] {{ color: {t["mono"]}; }}
QToolButton[role="chipx"] {{
  background: transparent; border: none; border-radius: {m["chip_close"] // 2}px; padding: 0;
  min-width: {m["chip_close"]}px; max-width: {m["chip_close"]}px; min-height: {m["chip_close"]}px; color: {t["muted"]};
}}
QToolButton[role="chipx"]:hover, QToolButton[role="chipx"]:focus {{ background: {t["hover"]}; color: {t["ink"]}; }}
QPushButton[role="chip"] {{
  background: {t["surface"]}; border: 1px solid {t["edge"]}; border-radius: {m["chip_height"] // 2 - 1}px;
  padding: 0 {m["gap"] + 1}px; min-height: {m["chip_height"] - 2}px; max-height: {m["chip_height"] - 2}px;
  font-size: {m["small"]}px;
}}
QPushButton[role="chip"]:hover {{ background: {t["hover"]}; }}
QPushButton[role="chip"]:checked {{ background: {t["tint"]}; border-color: {t["accent"]}; color: {t["ink"]}; font-weight: 600; }}
QPushButton[role="chip"]:focus {{ border-color: {t["accent"]}; }}
QListWidget[role="suggest"] {{
  background: {t["surface"]}; border: 1px solid {t["edge"]}; border-radius: 6px; padding: 3px 0;
  max-height: {m["suggest_max"]}px; font-size: {m["small"] + 1}px;
}}
QListWidget[role="suggest"]::item {{ padding: 5px 9px; border-left: 3px solid transparent; color: {t["ink"]}; }}
QListWidget[role="suggest"]::item:selected {{ background: {t["hover"]}; border-left-color: {t["accent"]}; color: {t["ink"]}; }}
QListWidget[role="suggest"]::item:disabled {{ color: {t["muted"]}; }}
QListWidget[role="counties"] {{ background: {t["field"]}; border: 1px solid {t["line"]}; border-radius: {m["radius"]}px;
  max-height: {m["county_list"]}px; font-size: {m["small"]}px; }}
QFrame#keptNotice {{ background: {t["soft"]}; border: 1px solid {t["line"]}; border-radius: 6px; }}
QFrame#keptNotice QLabel {{ font-size: {m["small"]}px; background: transparent; }}
QFrame#queryFoot {{ background: {t["surface"]}; border-top: 1px solid {t["line"]}; }}
QPushButton[role="disclosure"] {{ background: transparent; border: none; text-align: left; padding: 2px 0; font-weight: 600; }}
QPushButton[role="disclosure"]:focus {{ color: {t["accent"]}; }}
QFrame#undoNotice {{ background: {t["tint"]}; border: 1px solid {t["accent"]}; border-radius: 6px; }}
QFrame#undoNotice QLabel {{ background: transparent; }}

QScrollBar:vertical {{ background: transparent; width: 10px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; }}
QScrollBar::handle {{ background: {t["edge"]}; border-radius: 4px; min-height: 24px; min-width: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""


class ThemeState:
    """Which theme is applied, and the setting it came from."""

    def __init__(self) -> None:
        self.appearance = "dark"
        self.name = "dark"
        self._connected = False


STATE = ThemeState()


def apply_theme(app: QApplication, appearance: str) -> str:
    """Apply the theme the setting asks for (``dark``, ``light`` or
    ``system``) to the whole application; the theme's name."""
    name = resolve(appearance, system_is_dark())
    app.setStyle("Fusion")
    app.setPalette(palette(name))
    app.setStyleSheet(stylesheet(name, fixed_family()))
    for kind in ("QCheckBox", "QRadioButton"):  # after the style sheet, which would set them back
        app.setPalette(indicator_palette(name), kind)
    STATE.appearance = appearance
    STATE.name = name
    if not STATE._connected:
        try:
            app.styleHints().colorSchemeChanged.connect(lambda *_: _follow(app))
            STATE._connected = True
        except AttributeError:
            pass
    return name


def _follow(app: QApplication) -> None:
    if STATE.appearance == "system":
        apply_theme(app, "system")


def colour(key: str) -> QColor:
    """A colour of the applied theme, for the few things drawn by hand."""
    return QColor(THEMES[STATE.name][key])
