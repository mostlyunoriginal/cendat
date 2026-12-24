"""The theme as data. No Qt here.

The colours are the accepted prototype's variables, under the same names,
for the dark theme (the default) and the light one. The metrics are the
prototype's sizes, and the few layout sizes the window needs; no widget
writes a colour, a size or a font of its own: :mod:`cendat_gui.theme.apply`
builds the palette and the style sheet from these, and widgets take sizes
from :data:`METRICS`.
"""

from __future__ import annotations

DARK = {
    "ink": "#e4e9f1", "muted": "#a2afbf", "line": "#343e4c", "edge": "#536277", "hover": "#2b3543",
    "surface": "#1c232e", "soft": "#242d39", "chrome": "#151b24", "deep": "#111822", "panel": "#19202b",
    "field": "#161d27",
    "accent": "#66dcc3", "strong": "#8ee9d5", "tint": "#203d40", "on": "#0a2824",
    "good": "#7bdac0", "warning": "#3d3223", "warn": "#ffd28a", "bad": "#ff9b8f", "badtint": "#432a2a",
    "zebra": "#1a212b", "mono": "#b1cbee", "sim": "#c9a7ff", "simtint": "#2c2540",
    "ring": "#c8d2df",
}

LIGHT = {
    "ink": "#1b2733", "muted": "#5d6b79", "line": "#d5dbe2", "edge": "#aab5c1", "hover": "#eef2f6",
    "surface": "#ffffff", "soft": "#f4f6f8", "chrome": "#eceff3", "deep": "#dfe4ea", "panel": "#f8f9fb",
    "field": "#ffffff",
    "accent": "#0f766e", "strong": "#0b5f59", "tint": "#dff3ef", "on": "#ffffff",
    "good": "#11795f", "warning": "#fff3dc", "warn": "#8a5300", "bad": "#b4232c", "badtint": "#fde8e8",
    "zebra": "#f9fafb", "mono": "#24508a", "sim": "#6b3fc0", "simtint": "#f1eafe",
    "ring": "#7d8a98",
}

#: ``ring`` is not a prototype variable: it is what the platform style draws
#: the ring of an unticked check box or radio button from (a little darker
#: than this), so that one is visible on the theme's surfaces.
THEMES = {"dark": DARK, "light": LIGHT}
DEFAULT = "dark"

#: Sizes in pixels (the prototype's ``--radius``, ``--ctrl``, ``--size`` and
#: the sizes of its window parts). No font family is named here: the
#: interface uses the platform's own font, and the fixed-width family is
#: the platform's, chosen where the style sheet is built
#: (:func:`cendat_gui.theme.apply.fixed_family`), since naming a family a
#: platform lacks costs it a search for a substitute at start-up.
METRICS = {
    "radius": 4,
    "card_radius": 10,
    "ctrl": 29,
    "size": 13,
    "small": 12,
    "tiny": 11,
    "h1": 24,
    "h2": 17,
    "h3": 14,
    "gap": 8,
    "pad": 10,
    "pad_wide": 18,
    "home_pad": 28,
    "home_width": 1000,
    "tabstrip": 36,
    "tab_min": 150,
    "tab_max": 300,
    "toolbar": 41,
    "footer": 30,
    "query_pane": 330,
    "results_min": 480,
    "log_entries": 1000,
    "window_width": 1440,
    "window_height": 900,
    "window_min_width": 1060,
    "window_min_height": 640,
    "dialog_width": 560,
    "progress_height": 6,
    "field_label": 86,
    "column_width": 132,
    "column_max": 240,
    "row_height": 26,
    # The field a row number is typed in, above a table shown in parts.
    "row_field": 130,
    # The query pane (the prototype's .qf, .qchip, .qsugg, .qopt).
    "chip_radius": 11,
    "chip_height": 23,
    "chip_gap": 4,
    "field_pad": 10,
    "suggest_max": 330,
    "suggest_row": 40,
    "county_list": 180,
    "chip_close": 20,
    # The request plan's text takes at most six rows' height and scrolls
    # inside its own area above that; the fields above it keep at least
    # this much (a field's head, a row of chips and its input, and more).
    "plan_max": 156,
    "query_fields_min": 160,
}



def resolve(appearance: str, system_dark: bool | None) -> str:
    """The theme to use for a setting (``dark``, ``light`` or ``system``)
    and what the system says (True dark, False light, None unknown: dark,
    the app's default)."""
    if appearance in THEMES:
        return appearance
    if system_dark is None:
        return DEFAULT
    return "dark" if system_dark else "light"
