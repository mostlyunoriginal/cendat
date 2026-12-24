"""Pictures of the app for review: the demo's data, the offscreen platform.

Usage (from the repository, with the app's environment):

    QT_QPA_PLATFORM=offscreen python gui/tools/screenshots.py OUT_FOLDER [--rows N] [--themes dark light]

Writes one PNG per state and theme, at 1440 by 900: the home screen; a tab
before running; a run in progress; a complete table; the table sorted; an
incomplete result with its notice; the key dialog; the About dialog; the
Settings dialog with no key stored, with a key in the (in-memory)
keychain, and scrolled to its lower sections; and the query pane's states: empty, half-built with a reason, suggestions open
under Variables, Within with two states (one opened to its counties), a
name kept where available, the request plan opened, the plan when the
service refused the key, made again once a key is entered, and when a
list of places could not be read (also at the window's minimum height),
the question a change of product asks, and the Large sample's variable
chips (``--pane`` takes only those); and a table with more rows than Qt can
count, shown a million at a time: its first rows, a row gone to by number,
the short last rows, a number past the end, a refused sort, and rows that
could not be read (``--tall`` takes only those; the rows are the large
sample's, repeated, and the count is made up). It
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
from PySide6.QtWidgets import QApplication, QScrollArea  # noqa: E402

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
        print(f"  (gave up waiting after {timeout:g} s)", file=sys.stderr, flush=True)
        return False
    end = time.monotonic() + settle
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    return True


def run_when_checked(app: QApplication, window, tab) -> None:
    """Run the tab once the check of its query has come back (Run waits
    for it), so each picture shows one outcome whatever the timing."""
    pump(app, lambda: tab.pane is None or not tab.pane.checking)
    window.run_tab(tab)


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
        print(f"  {path.name}", flush=True)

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
    run_when_checked(app, window, slow_tab)
    pump(app, lambda: ctx.demo.gate.entered and slow_tab.controller.progress is not None
         and slow_tab.runlog.total_entries > 5, settle=0.3)
    save("03-running")
    ctx.tabs.cancel(slow_tab)
    pump(app, lambda: not slow_tab.running)

    ctx.tabs.activate(tab)
    run_when_checked(app, window, tab)
    page = window.views[tab.id].page
    # A query the check refused does not run: the picture shows why.
    pump(app, lambda: not tab.running and (table_ready(page) or not tab.has_result and tab.message is not None),
         settle=0.3)
    if not table_ready(page):
        print(f"  (the large sample did not run: {tab.message})", file=sys.stderr, flush=True)
    save("04-complete-table")

    if table_ready(page):
        table = page.panels["table"]
        table.sort(4)
        pump(app, lambda: not table.sorting and table_ready(page), settle=0.3)
        table.sort(4)  # the other way: largest first
        pump(app, lambda: not table.sorting and table_ready(page), settle=0.3)
        save("05-sorted")

    inc_tab = ctx.tabs.open(incomplete.query, incomplete.name)
    run_when_checked(app, window, inc_tab)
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

    settings = window.open_settings()
    pump(app, lambda: settings.isVisible(), settle=0.2)
    save("09-settings-no-key", with_dialog(window, settings, theme))
    settings.reject()
    # The demo's fabricated key, checked by the demo and kept in its keychain
    # held in memory (never the system's).
    from cendat.testing import TEST_KEY

    from cendat_gui.store.key import KEYCHAIN

    kept = ctx.keys.set_key(TEST_KEY, remember=True)
    ctx.jobs.watch("demo key", kept, lambda outcome: ctx.note_key_outcome(outcome.value))
    pump(app, lambda: ctx.keys.where == KEYCHAIN and ctx.key_outcome is not None)
    settings = window.open_settings()
    pump(app, lambda: settings.isVisible(), settle=0.2)
    save("10-settings-key-in-keychain", with_dialog(window, settings, theme))
    scroll = settings.findChild(QScrollArea, "settingsScroll")
    scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
    pump(app, lambda: True, settle=0.2)
    settings.attributes_check.setChecked(True)  # a ticked box beside the unticked radio buttons
    pump(app, lambda: True, settle=0.2)
    save("11-settings-lower-sections", with_dialog(window, settings, theme))
    settings.attributes_check.setChecked(False)
    settings.reject()

    window.begin_quit()
    pump(app, lambda: window.finished, 30.0)
    window.deleteLater()
    app.processEvents()
    return written


class Repeated:
    """``n_rows`` made-up rows: those of a real view, over and over. Reads
    fail while ``broken``."""

    def __init__(self, view, n_rows: int) -> None:
        self.view = view
        self.columns = view.columns
        self.n_rows = n_rows
        self.broken = False

    def column_sources(self, which):
        return self.view.column_sources(which)

    def present(self, which, start, stop):
        return (True,) * (stop - start)

    def page(self, start, stop, *, columns=None, typed=False):
        if self.broken:
            raise OSError(5, "Input/output error")
        return self.view.take([i % self.view.n_rows for i in range(start, stop)], columns=columns, typed=typed)


def shoot_tall(app: QApplication, out: Path, theme: str) -> list:
    """A table taller than Qt can count."""
    import dataclasses

    written = []
    ctx = for_demo(large_rows=5000)
    apply_theme(app, theme)
    window = MainWindow(ctx, confirm=lambda *_: True, choose_file=lambda: "")
    window.resize(METRICS["window_width"], METRICS["window_height"])
    window.show()
    pump(app, lambda: ctx.tabs.restored and ctx.tabs.tabs)
    tab = ctx.tabs.active
    window.choose(tab, ctx.samples[0].query, ctx.samples[0].name)
    pump(app, lambda: window.views[tab.id].page is not None)
    run_when_checked(app, window, tab)
    page = window.views[tab.id].page
    pump(app, lambda: not tab.running and not tab.controller.jobs() and table_ready(page), settle=0.2)
    panel = page.panels["table"]
    tall = Repeated(panel.model.view, 97_810_002)
    tab.facts = dataclasses.replace(tab.facts, rows=tall.n_rows)
    reader = tab.controller.acquire()  # the real rows stay open under the made-up ones

    def save(name: str) -> None:
        pump(app, lambda: panel.model.pending() == 0, settle=0.2)
        path = out / f"{theme}-{name}.png"
        window.grab().save(str(path))
        written.append(path)
        print(f"  {path.name}", flush=True)

    def go(text: str) -> None:
        panel.row_field.setText(text)
        panel.go_button.click()

    panel.model.set_source(tall, reader=reader)
    page.refresh()
    save("40-tall-first-rows")
    go("83,500,000")
    save("41-tall-row-gone-to")
    go("97810002")
    save("42-tall-short-last-rows")
    go("97810003")
    save("43-tall-row-past-the-end")
    panel.row_field.clear()
    panel._say_row(None)
    panel.sort(4)
    save("44-tall-refused-sort")
    panel.dismiss_sort_button.click()
    tall.broken = True
    go("50,000,000")
    pump(app, panel.read_notice.isVisible)
    save("45-tall-rows-not-read")
    size = window.size()
    window.resize(METRICS["window_min_width"], METRICS["window_min_height"])
    pump(app, lambda: window.width() == METRICS["window_min_width"], settle=0.3)
    save("46-tall-at-the-minimum-size")
    window.resize(size)
    tall.broken = False
    panel.retry_read_button.click()
    pump(app, lambda: panel.model.pending() == 0 and not panel.read_notice.isVisible(), settle=0.2)

    window.begin_quit()
    pump(app, lambda: window.finished, 30.0)
    window.deleteLater()
    app.processEvents()
    return written


def shoot_pane(app: QApplication, out: Path, theme: str) -> list:
    """The query pane's states, built by typing over the demo's catalog."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent

    def press(widget, key, text: str = "") -> None:
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QApplication.sendEvent(widget, QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier, text))

    def type_text(widget, text: str) -> None:
        for ch in text:
            press(widget, 0, ch)

    from cendat_gui.draft.model import Draft, LevelChoice

    written = []
    ctx = for_demo(large_rows=1000)
    apply_theme(app, theme)
    window = MainWindow(ctx, confirm=lambda *_: True, choose_file=lambda: "")
    window.resize(METRICS["window_width"], METRICS["window_height"])
    window.show()

    def save(name: str, picture=None) -> None:
        app.processEvents()
        path = out / f"{theme}-{name}.png"
        (picture or window.grab()).save(str(path))
        written.append(path)
        print(f"  {path.name}", flush=True)

    pump(app, lambda: ctx.tabs.restored and ctx.tabs.tabs)
    tab = ctx.tabs.active
    view = window.views[tab.id]
    view.home.new_query.click()
    pump(app, lambda: view.page is not None, settle=0.2)
    page = view.page
    pane = page.query_pane
    model = tab.pane
    save("20-pane-empty")

    # The product list cannot be read: said at Product, with "Try again".
    from cendat.contracts import Issue, MetadataUnavailableError

    catalog = ctx.engine.catalog
    real_products = catalog.products

    def unreadable(*_args, **_kwargs):
        raise MetadataUnavailableError(Issue(code="metadata.unavailable",
                                             message="The Census API's list of products could not be read."))

    catalog.products = unreadable
    ctx.tabs.reads._cache.clear()
    failing = ctx.tabs.open()
    ctx.tabs.choose(failing, None)
    fview = window.views[failing.id]
    pump(app, lambda: fview.page is not None and fview.page.query_pane.fields["product"].failure_row.isVisible(),
         settle=0.2)
    save("27-pane-product-list-failed")
    catalog.products = real_products
    fview.page.query_pane.fields["product"].retry.click()
    pump(app, lambda: not fview.page.query_pane.fields["product"].failure_row.isVisible())
    ctx.tabs.close(failing)
    ctx.tabs.activate(tab)
    pump(app, lambda: view.isVisible(), settle=0.1)

    def typed(field: str, text: str, wanted) -> None:
        fb = pane.fields[field]
        fb.input.setFocus()
        type_text(fb.input, text)
        pump(app, lambda: fb.current() is not None and wanted(fb.current().value))
        press(fb.input, Qt.Key.Key_Return)

    typed("product", "acs5", lambda v: v == "acs/acs5")
    typed("vintages", "2022", lambda v: v == (2022,))
    typed("levels", "county", lambda v: v.name == "county")
    pump(app, lambda: "Choose where" in pane.why.text(), settle=0.2)
    save("21-pane-half-built")

    typed("within", "Delaware", lambda v: v == ("state", "10"))
    typed("within", "Rhode Island", lambda v: v == ("state", "44"))
    chip = pane.fields["within"].chip(("state", "10"))
    chip.button.click()
    pump(app, lambda: pane.county_box.isVisible(), settle=0.2)
    ticks = pane.county_list
    ticks.item(1).setCheckState(Qt.CheckState.Unchecked)
    pump(app, lambda: model.draft.scope.state("10").counties is not None, settle=0.2)
    save("22-pane-state-open-under-its-chip")

    chip.button.click()  # closed again
    pump(app, lambda: not pane.county_box.isVisible())
    fb = pane.fields["variables"]
    fb.input.setFocus()
    type_text(fb.input, "B01001")
    pump(app, lambda: fb.list.isVisible() and bool(fb.suggestions), settle=0.2)
    save("23-pane-variable-suggestions")
    press(fb.input, Qt.Key.Key_Escape)
    fb.input.clear()

    typed("variables", "B01001_003E", lambda v: v == ("variable", "B01001_003E"))
    pump(app, lambda: pane.kept.isVisible() and page.run_button.isEnabled(), settle=0.3)
    pane.scroll.ensureWidgetVisible(pane.kept)
    save("24-pane-kept-where-available")

    pane.plan_button.click()
    pump(app, lambda: "Making the plan sent" in pane.plan_detail.text(), settle=0.3)
    save("25-pane-plan-open")
    pane.plan_button.click()

    # The request plan when a list of places is refused or cannot be read:
    # the demo's engine plans a query whose tracts are found by listing
    # counties first, and the demo's service is scripted to answer those
    # listings with a refusal of the key, then with a server error. Every
    # word of the plan is the app's or the engine's own.
    from cendat.testing import TEST_KEY, Fatal

    from cendat_gui.draft.tabdraft import KEY_REFUSED, READY

    listed = ctx.tabs.open()
    lview = window.views[listed.id]
    pump(app, lambda: lview.home is not None)
    lview.home.new_query.click()
    pump(app, lambda: lview.page is not None)
    lpane = lview.page.query_pane
    tract = LevelChoice("tract", ("state", "county"), "140")
    ctx.tabs.edit_draft(listed, Draft(dataset="test/listed", vintages=(2023,), levels=(tract,),
                                      variables=("B01001_001E",)).add_state("10").add_state("44"))
    pump(app, lambda: listed.query is not None and not listed.pane.checking)
    case = ctx.demo.scenario.case_for(listed.query)
    case.on("lookup", *[Fatal(kind="invalid_key", status=302) for _ in range(8)])
    lpane.plan_button.click()
    pump(app, lambda: listed.pane.preview.status == KEY_REFUSED and lpane.plan_key.isVisible(), settle=0.3)
    save("28-pane-plan-key-refused")

    # A key entered while the plan says the key was refused: the plan is
    # made again, without closing and opening it.
    case.rules.clear()
    dialog = window.open_key_dialog()
    pump(app, lambda: dialog.isVisible())
    dialog.field.setText(TEST_KEY)
    dialog.save_button.click()
    pump(app, lambda: listed.pane.preview.status == READY and "planned" in lpane.plan_detail.text(), settle=0.3)
    save("31-pane-plan-made-after-a-key-was-entered")
    lpane.plan_button.click()

    case.on("lookup", *[Fatal(kind="server_error", status=503) for _ in range(8)])
    lpane.plan_button.click()
    pump(app, lambda: listed.pane.preview.status == READY and "incomplete" in lpane.plan_detail.text(), settle=0.3)
    save("29-pane-plan-incomplete")
    size = window.size()
    window.resize(METRICS["window_min_width"], METRICS["window_min_height"])
    pump(app, lambda: window.height() == METRICS["window_min_height"], settle=0.3)
    save("32-pane-plan-incomplete-at-the-minimum-height")
    window.resize(size)
    pump(app, lambda: window.size() == size, settle=0.2)
    lpane.plan_button.click()
    case.rules.clear()
    ctx.tabs.close(listed)
    ctx.tabs.activate(tab)
    pump(app, lambda: view.isVisible(), settle=0.1)

    typed("product", "test/large", lambda v: v == "test/large")
    pump(app, lambda: pane.dialog is not None and pane.dialog.isVisible(), settle=0.3)
    save("26-pane-product-change", with_dialog(window, pane.dialog, theme))
    pane.dialog.keep_button.click()
    pump(app, lambda: pane.dialog is None)

    # The Large sample, taken from a new tab's home screen: every variable
    # chip shows its label under its identifier.
    large = ctx.tabs.open()
    lview = window.views[large.id]
    pump(app, lambda: lview.home is not None and bool(lview.home.sample_buttons))
    lview.home.sample_buttons[0].click()
    pump(app, lambda: lview.page is not None and large.name == ctx.samples[0].name)
    lpane = lview.page.query_pane
    chips = lpane.fields["variables"]
    pump(app, lambda: ctx.tabs.reads.get(("variables", "acs/acs5", 2023)) is not None and not chips.settling
         and len(chips.widgets) == 8 and all(w.text_label.full != w.code_label.text() for w in chips.widgets),
         settle=0.3)
    lpane.scroll.ensureWidgetVisible(chips)
    save("30-pane-large-sample-chips")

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
    parser.add_argument("--pane", action="store_true", help="only the query pane's states")
    parser.add_argument("--tall", action="store_true", help="only the table taller than Qt can count")
    args = parser.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication(["cendat-screenshots"])
    app.setQuitOnLastWindowClosed(False)
    written = []
    for theme in args.themes:
        print(theme)
        if not args.pane and not args.tall:
            written += shoot(app, out, theme, args.rows)
        if not args.tall:
            written += shoot_pane(app, out, theme)
        if not args.pane:
            written += shoot_tall(app, out, theme)
    print(f"{len(written)} pictures in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
