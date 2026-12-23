"""Every sample the demo offers, taken from the home screen as a user
would: it compiles, its check comes back with nothing to say (none of the
demo's samples is meant to show "kept where available"), and it runs to
the end it exists to show. The demo's engine checks a query's names
against its own catalog, so a sample asking for a name the catalog lacks
is caught here."""

import pytest

pytest.importorskip("PySide6.QtWidgets")

from cendat_gui import context as context_module  # noqa: E402
from cendat_gui.draft.tabdraft import CLEAN  # noqa: E402
from cendat_gui.shell.main_window import MainWindow  # noqa: E402
from cendat_gui.tabs import CANCELLED, COMPLETE, INCOMPLETE  # noqa: E402

from .windowkit import harness, qapp  # noqa: E402, F401

#: What each sample exists to show, by the tab name it opens.
ENDS = {"Demo: large": COMPLETE, "Demo: incomplete": INCOMPLETE, "Demo: slow": CANCELLED, "Demo: quick": COMPLETE}


def test_every_demo_sample_checks_clean_and_runs_to_the_end_it_shows(harness, tmp_path):
    ctx = context_module.for_demo(tmp_path, large_rows=2000)
    window = MainWindow(ctx, confirm=harness.confirm, choose_file=lambda: "")
    window.show()
    try:
        harness.pump(lambda: ctx.tabs.restored and ctx.tabs.tabs)
        assert [s.name for s in ctx.samples] == list(ENDS)
        for index, sample in enumerate(ctx.samples):
            tab = ctx.tabs.active if index == 0 else window.new_tab()
            view = window.views[tab.id]
            harness.pump(lambda: view.home is not None and len(view.home.sample_buttons) == len(ctx.samples))
            view.home.sample_buttons[index].click()
            harness.pump(lambda: view.page is not None and tab.name == sample.name)
            pane = tab.pane
            harness.pump(lambda: tab.query is not None and not pane.checking)
            assert pane.check.status == CLEAN and not pane.issues(), (sample.name, pane.check)
            assert not pane.compiled.kept, sample.name
            page = view.page
            harness.pump(lambda: page.run_button.isEnabled())
            page.run_button.click()
            assert tab.running, (sample.name, tab.message)
            if ENDS[sample.name] == CANCELLED:
                harness.pump(lambda: ctx.demo.gate.entered and tab.controller.progress is not None)
                assert tab.running  # held: slow enough to cancel
                page.cancel_button.click()
            harness.pump(lambda: not tab.running and tab.controller.last_state is not None, 60.0)
            assert tab.badge == ENDS[sample.name], (sample.name, tab.badge, tab.message)
            if ENDS[sample.name] == INCOMPLETE:
                harness.pump(lambda: page.retry_button.isVisible())
            if ENDS[sample.name] == COMPLETE:
                table = page.panels["table"]
                harness.pump(lambda: table.model.view is not None and table.model.rowCount() > 0)
    finally:
        harness.quit(window)
        window.deleteLater()


def test_the_large_samples_chips_each_show_their_label(harness, tmp_path):
    from cendat_gui.demo import LABELS
    from cendat_gui.workbench.query_pane import shorten

    ctx = context_module.for_demo(tmp_path, large_rows=200)
    window = MainWindow(ctx, confirm=harness.confirm, choose_file=lambda: "")
    window.show()
    try:
        harness.pump(lambda: ctx.tabs.restored and ctx.tabs.tabs)
        tab = ctx.tabs.active
        view = window.views[tab.id]
        harness.pump(lambda: view.home is not None and view.home.sample_buttons)
        view.home.sample_buttons[0].click()  # Large
        harness.pump(lambda: view.page is not None and tab.name == ctx.samples[0].name)
        fb = view.page.query_pane.fields["variables"]
        names = tuple(f"B{k:05d}_001E" for k in range(8))
        assert tab.pane.draft.variables == names
        wanted = [(n, shorten(LABELS[n], 30)) for n in names]

        def shown():
            return [(w.code_label.text(), w.text_label.full) for w in fb.widgets]

        # The labels come from the catalog's read of the product's variables,
        # and the chips are made a few at a time: wait for exactly that.
        index_key = ("variables", "acs/acs5", 2023)
        harness.pump(lambda: ctx.tabs.reads.get(index_key) is not None and not fb.settling and len(fb.widgets) == 8)
        try:
            harness.pump(lambda: shown() == wanted)  # the refresh after the read's arrival
        except AssertionError:
            pass  # said below, with what the chips show
        assert shown() == wanted
        assert all(code != text for code, text in shown()), shown()
    finally:
        harness.quit(window)
        window.deleteLater()
