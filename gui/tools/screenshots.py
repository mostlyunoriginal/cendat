"""Pictures of the app for review: the demo's data, the offscreen platform.

Usage (from the repository, with the app's environment):

    QT_QPA_PLATFORM=offscreen python gui/tools/screenshots.py OUT_FOLDER [--rows N] [--themes dark light]

Writes one PNG per state and theme, at 1440 by 900: the home screen; a tab
before running; a run in progress; a complete table; the table sorted; an
incomplete result with its notice; the key dialog; the About dialog. It
uses ``--demo``'s context (the test kit's engine over the fake API, a
fabricated key, a keychain held in memory, a throwaway folder): no network,
no system keychain. Offscreen font rendering is crude: judge structure,
spacing and colour, not type.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cendat_gui.context import for_demo  # noqa: E402
from cendat_gui.shell.main_window import MainWindow  # noqa: E402
from cendat_gui.theme.apply import apply_theme  # noqa: E402
from cendat_gui.theme.tokens import METRICS, THEMES  # noqa: E402

BOUND = 60.0


def pump(app: QApplication, predicate, timeout: float = BOUND, settle: float = 0.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            break
        time.sleep(0.01)
    else:
        print(f"  (gave up waiting after {timeout:g} s)", file=sys.stderr)
        return False
    end = time.monotonic() + settle
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    return True


def table_ready(page) -> bool:
    model = page.panels["table"].model
    return model.view is not None and model.pending() == 0 and bool(model.cached_pages())


def with_dialog(window, dialog, theme: str):
    """The window with the dialog drawn over it, centred, the window dimmed."""
    picture = window.grab()
    over = dialog.grab()
    painter = QPainter(picture)
    shade = QColor(THEMES[theme]["deep"])
    shade.setAlpha(150)
    painter.fillRect(picture.rect(), shade)
    x = (picture.width() - over.width()) // 2
    y = (picture.height() - over.height()) // 3
    painter.drawPixmap(x, y, over)
    painter.end()
    return picture


def shoot(app: QApplication, out: Path, theme: str, rows: int) -> list:
    written = []
    ctx = for_demo(large_rows=rows)
    apply_theme(app, theme)
    window = MainWindow(ctx, confirm=lambda *_: True, choose_file=lambda: "")
    window.resize(METRICS["window_width"], METRICS["window_height"])
    window.show()

    def save(name: str, picture=None) -> None:
        app.processEvents()
        path = out / f"{theme}-{name}.png"
        (picture or window.grab()).save(str(path))
        written.append(path)
        print(f"  {path.name}")

    large, incomplete, slow, _quick = ctx.samples
    pump(app, lambda: ctx.tabs.restored and ctx.tabs.tabs)
    home = window.views[ctx.tabs.active.id].home
    pump(app, lambda: "Loading" not in home.recent_box.itemAt(0).widget().text(), settle=0.2)
    save("01-home")

    tab = ctx.tabs.active
    window.choose(tab, large.query, large.name)
    pump(app, lambda: window.views[tab.id].page is not None, settle=0.2)
    save("02-before-running")

    slow_tab = ctx.tabs.open(slow.query, slow.name)
    window.run_tab(slow_tab)
    pump(app, lambda: ctx.demo.gate.entered and slow_tab.controller.progress is not None
         and slow_tab.runlog.total_entries > 5, settle=0.3)
    save("03-running")
    ctx.tabs.cancel(slow_tab)
    pump(app, lambda: not slow_tab.running)

    ctx.tabs.activate(tab)
    window.run_tab(tab)
    page = window.views[tab.id].page
    pump(app, lambda: not tab.running and table_ready(page), settle=0.3)
    save("04-complete-table")

    table = page.panels["table"]
    table.sort(4)
    pump(app, lambda: not table.sorting and table_ready(page), settle=0.3)
    table.sort(4)  # the other way: largest first
    pump(app, lambda: not table.sorting and table_ready(page), settle=0.3)
    save("05-sorted")

    inc_tab = ctx.tabs.open(incomplete.query, incomplete.name)
    window.run_tab(inc_tab)
    inc_page = window.views[inc_tab.id].page
    pump(app, lambda: not inc_tab.running and table_ready(inc_page), settle=0.3)
    save("06-incomplete")

    dialog = window.open_key_dialog()
    pump(app, lambda: dialog.isVisible(), settle=0.2)
    save("07-key-dialog", with_dialog(window, dialog, theme))
    dialog.reject()

    about = window.open_about()
    pump(app, lambda: about.notices.toPlainText() != "Loading…", settle=0.2)
    save("08-about", with_dialog(window, about, theme))
    about.reject()

    window.begin_quit()
    pump(app, lambda: window.finished, 30.0)
    window.deleteLater()
    app.processEvents()
    return written


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", help="folder for the PNG files")
    parser.add_argument("--rows", type=int, default=50_000, help="rows per vintage of the large demo query")
    parser.add_argument("--themes", nargs="+", default=["dark", "light"], choices=sorted(THEMES))
    args = parser.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication(["cendat-screenshots"])
    app.setQuitOnLastWindowClosed(False)
    written = []
    for theme in args.themes:
        print(theme)
        written += shoot(app, out, theme, args.rows)
    print(f"{len(written)} pictures in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
