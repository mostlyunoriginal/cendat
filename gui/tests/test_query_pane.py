"""The query pane in the window, offscreen, on the fake service: built by
keyboard from an empty tab to a run; text from outside shown as text; a
restart restores a half-built pane; kept where available; the preview;
a change of product and its Undo."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QLabel, QWidget  # noqa: E402

from cendat.contracts import GroupRecord, ProductRef, VariableRecord  # noqa: E402

from cendat_gui.draft.model import Draft, LevelChoice  # noqa: E402
from cendat_gui.draft.suggest import VariableIndex  # noqa: E402
from cendat_gui.draft.tabdraft import CLEAN, ISSUES, NO_KEY, READY  # noqa: E402
from cendat_gui.tabs import COMPLETE  # noqa: E402

from .windowkit import SERVICE, harness, qapp  # noqa: E402, F401

STATE = LevelChoice("state", (), "040")
COUNTY = LevelChoice("county", ("state",), "050")
TRACT = LevelChoice("tract", ("state", "county"), "140")


def new_query(harness, tmp_path, **kwargs):
    ctx, window = harness.launch(tmp_path, SERVICE, **kwargs)
    tab = ctx.tabs.active
    view = window.views[tab.id]
    home = view.home
    home.new_query.setFocus()
    QTest.keyClick(home.new_query, Qt.Key.Key_Space)  # "New query", from the keyboard
    harness.pump(lambda: view.page is not None and view.currentWidget() is view.page)
    return ctx, window, tab, view.page


def type_and_take(harness, pane, field, text, wanted):
    fb = pane.fields[field]
    fb.input.setFocus()
    QTest.keyClicks(fb.input, text)
    harness.pump(lambda: fb.current() is not None and wanted(fb.current().value))
    QTest.keyClick(fb.input, Qt.Key.Key_Return)
    assert fb.input.text() == "" and not fb.list.isVisible()


def test_built_by_keyboard_from_a_new_tab_to_a_complete_run(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    harness.pump(lambda: pane.fields["product"].input.hasFocus())  # a new query: the focus in Product
    assert pane.why.text() == "Choose a product" and not page.run_button.isEnabled()
    type_and_take(harness, pane, "product", "acs5", lambda v: v == "acs/acs5")
    assert tab.pane.draft.dataset == "acs/acs5" and tab.pane.draft.vintages == (2023,)
    type_and_take(harness, pane, "levels", "county", lambda v: v == COUNTY)
    harness.pump(lambda: "Choose where" in pane.why.text())
    type_and_take(harness, pane, "within", "Delaware", lambda v: v == ("state", "10"))
    type_and_take(harness, pane, "variables", "B01001_001E", lambda v: v == ("variable", "B01001_001E"))
    harness.pump(lambda: tab.pane.check.status == CLEAN and page.run_button.isEnabled())
    assert pane.summary.text() == "Returns every county in Delaware: 3 counties."
    page.run_button.setFocus()
    QTest.keyClick(page.run_button, Qt.Key.Key_Space)
    harness.pump(lambda: not tab.running and tab.badge == COMPLETE)
    assert tab.facts.rows == 3
    # Backspace in an empty input removes the last chip.
    pane.fields["variables"].input.setFocus()
    QTest.keyClick(pane.fields["variables"].input, Qt.Key.Key_Backspace)
    assert tab.pane.draft.variables == ()
    harness.pump(lambda: tab.stale and page.run_button.text() == "Run again" and not page.run_button.isEnabled())
    assert "earlier version" in page.stale.text()  # the result is marked, even though the draft no longer compiles


def test_down_up_move_and_escape_closes_the_list(harness, tmp_path):
    _ctx, _window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    fb = pane.fields["within"]
    fb.input.setFocus()
    QTest.keyClicks(fb.input, "new")
    assert fb.list.isVisible() and len(fb.suggestions) > 2 and fb.list.currentRow() == 0
    QTest.keyClick(fb.input, Qt.Key.Key_Down)
    QTest.keyClick(fb.input, Qt.Key.Key_Down)
    QTest.keyClick(fb.input, Qt.Key.Key_Up)
    assert fb.list.currentRow() == 1 and fb.input.hasFocus()  # the list never takes the focus
    chosen = fb.current().value
    QTest.keyClick(fb.input, Qt.Key.Key_Escape)
    assert not fb.list.isVisible() and fb.input.text() == "new"
    QTest.keyClick(fb.input, Qt.Key.Key_Down)
    QTest.keyClick(fb.input, Qt.Key.Key_Down)
    QTest.keyClick(fb.input, Qt.Key.Key_Return)
    assert tab.pane.draft.scope.state(chosen[1]) is not None


def test_a_refresh_keeps_the_text_and_the_caret_being_typed(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    type_and_take(harness, pane, "product", "acs5", lambda v: v == "acs/acs5")
    fb = pane.fields["variables"]
    fb.input.setFocus()
    QTest.keyClicks(fb.input, "B0100")
    fb.input.setCursorPosition(2)
    before = pane.refreshes
    ctx.tabs.edit_draft(tab, tab.pane.draft.add_level(COUNTY))  # an edit elsewhere: the pane refreshes
    window.views[tab.id].refresh()
    assert pane.refreshes > before
    assert fb.input.text() == "B0100" and fb.input.cursorPosition() == 2 and fb.input.hasFocus()


def test_a_chip_under_a_pressed_pointer_is_not_replaced(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    ctx.tabs.edit_draft(tab, Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY, STATE)))
    fb = pane.fields["levels"]
    harness.pump(lambda: len(fb.widgets) == 2)
    chip = fb.widgets[0]
    QTest.mousePress(chip.remove, Qt.MouseButton.LeftButton)
    ctx.tabs.edit_draft(tab, tab.pane.draft.add_level(TRACT))
    window.views[tab.id].refresh()
    assert fb.widgets[0] is chip and fb.pending  # waits for the release
    QTest.mouseRelease(chip.remove, Qt.MouseButton.LeftButton)
    harness.pump(lambda: [lv.name for lv in tab.pane.draft.levels] == ["state", "tract"])
    window.views[tab.id].refresh()
    assert [w.spec.key[1][0] for w in fb.widgets] == ["state", "tract"]


def test_text_from_outside_in_chips_and_suggestions_stays_text(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    ctx.tabs.edit_draft(tab, Draft(dataset="acs/acs5", vintages=(2023,), variables=("B01001_001E",)))
    product = ProductRef(dataset="acs/acs5", vintage=2023)
    markup = "<b>bold</b> <a href='https://example.invalid'>link</a> <img src=x>"
    index = VariableIndex([VariableRecord(product=product, name="B01001_001E", label=markup, groups=("B01001",))],
                          [GroupRecord(product=product, name="B01001", description=markup)])
    reads = ctx.tabs.reads
    harness.pump(lambda: reads.generation is not None)
    reads._cache[("variables", "acs/acs5", 2023)] = index  # what the service said, as if it said this
    window.views[tab.id].refresh()
    fb = pane.fields["variables"]
    chip = fb.chip(("variable", "B01001_001E"))
    texts = [w.text() for w in chip.findChildren(QLabel)]
    assert any("<b>bold</b>" in t for t in texts)
    assert all(w.textFormat() == Qt.TextFormat.PlainText for w in pane.findChildren(QLabel))
    fb.input.setFocus()
    QTest.keyClicks(fb.input, "B01001")
    harness.pump(lambda: fb.list.count() > 0 and fb.suggestions)
    assert any("<a href=" in fb.list.item(i).text() for i in range(fb.list.count()))
    assert all(not w.openExternalLinks() for w in pane.findChildren(QLabel))


def test_a_restart_restores_a_half_built_pane(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    half = Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(COUNTY,)).add_county("10", "001")
    ctx.tabs.edit_draft(tab, half)
    harness.quit(window)
    ctx2, window2 = harness.launch(tmp_path, SERVICE)
    (back,) = ctx2.tabs.tabs
    assert back.pane.draft == half and back.query is None
    page2 = window2.views[back.id].page
    pane2 = page2.query_pane
    harness.pump(lambda: "Choose a table or a variable" in pane2.why.text())
    assert [c.code for c in pane2.fields["product"].specs] == ["acs/acs5"]
    assert [s.text for s in pane2.fields["vintages"].specs if s.checked] == ["2022", "2023"]
    assert pane2.fields["variables"].need.text() == "Choose a table or a variable"


def test_kept_where_available_says_so_and_offers_to_drop_the_vintage(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(COUNTY,), variables=("B01001_003E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    harness.pump(lambda: tab.pane.check.status == CLEAN and pane.kept.isVisible())
    texts = [w.text() for w in pane.kept.findChildren(QLabel)]
    assert texts == ["B01001_003E is not published for 2022: kept where available (2023 only)."]
    assert {t.product.vintage for t in tab.query.targets} == {2023} and page.run_button.isEnabled()
    (drop,) = pane.drop_buttons
    assert drop.text() == "Drop 2022"
    drop.click()
    harness.pump(lambda: tab.pane.draft.vintages == (2023,) and not pane.kept.isVisible())


def test_a_name_no_vintage_has_is_shown_at_its_field_and_holds_run_back(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,), variables=("B99999_001E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    harness.pump(lambda: tab.pane.check.status == ISSUES and pane.fields["variables"].issue.isVisible())
    assert "B99999_001E" in pane.fields["variables"].issue.text() and not page.run_button.isEnabled()
    assert pane.why.text().startswith("Not yet runnable")


def test_the_preview_with_a_key_and_after_an_edit(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2023,), levels=(TRACT,), variables=("B01001_001E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    harness.pump(lambda: tab.pane.check.status == CLEAN)
    assert not pane.plan_detail.isVisible()  # closed by default
    pane.plan_button.setFocus()
    QTest.keyClick(pane.plan_button, Qt.Key.Key_Space)
    harness.pump(lambda: tab.pane.preview.status == READY and "requests" in pane.plan_detail.text())
    detail = pane.plan_detail.text()
    assert "planned" in detail and "Making the plan sent" in detail and "sends in all with" in detail
    ctx.tabs.edit_draft(tab, tab.pane.draft.add_variable("B01001_002E"))
    harness.pump(lambda: not pane.plan_detail.isVisible() and not pane.plan_button.isChecked())


def test_the_preview_without_a_key_says_so_and_offers_the_key_dialog(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path, keyed=False)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,), variables=("B01001_001E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    harness.pump(lambda: tab.pane.check.status == CLEAN)  # the check needs no key
    pane.plan_button.click()
    harness.pump(lambda: tab.pane.preview.status == NO_KEY and pane.plan_key.isVisible())
    assert "enter a key" in pane.plan_detail.text()
    pane.plan_key.click()
    harness.pump(lambda: window.key_dialog is not None and window.key_dialog.isVisible())
    window.key_dialog.reject()
    assert not any(s.keyed for s in harness.transport.sends())


def test_a_product_change_without_loss_changes_at_once_with_undo(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2023,), levels=(TRACT,), variables=("B00001_001E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    type_and_take(harness, pane, "product", "test/large", lambda v: v == "test/large")
    harness.pump(lambda: tab.pane.draft.dataset == "test/large" and pane.undo.isVisible())
    assert pane.dialog is None and "nothing was lost" in pane.undo_text.text()
    pane.undo_button.click()
    harness.pump(lambda: tab.pane.draft == d and not pane.undo.isVisible())


def test_a_product_change_that_loses_something_asks_and_undo_restores_exactly(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(COUNTY,),
              variables=("B00001_001E", "B01001_003E")).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    type_and_take(harness, pane, "product", "test/large", lambda v: v == "test/large")
    harness.pump(lambda: pane.dialog is not None and pane.dialog.isVisible())
    rows = {what: (text, lost) for what, text, lost in pane.dialog.rows}
    assert rows["Variables"][1] and "B01001_003E" in rows["Variables"][0]
    pane.dialog.keep_button.click()
    harness.pump(lambda: pane.dialog is None)
    assert tab.pane.draft == d
    type_and_take(harness, pane, "product", "test/large", lambda v: v == "test/large")
    harness.pump(lambda: pane.dialog is not None and pane.dialog.isVisible())
    pane.dialog.change_button.click()
    harness.pump(lambda: tab.pane.draft.dataset == "test/large" and pane.undo.isVisible())
    assert tab.pane.draft.variables == ("B00001_001E",)
    QTest.keyClick(pane.undo_button, Qt.Key.Key_Space)
    harness.pump(lambda: tab.pane.draft == d)


def test_a_closed_tab_receives_nothing(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,), variables=("B01001_001E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    fb = pane.fields["variables"]
    fb.input.setFocus()
    QTest.keyClicks(fb.input, "B01")
    refreshes = pane.refreshes
    ctx.tabs.close(tab)
    harness.pump(lambda: ctx.jobs.idle)
    assert pane.refreshes == refreshes  # the search, the check and the reads delivered nothing to it
    assert (tab.id, "pane") not in ctx.tabs.reads._wants and (tab.id, "compile") not in ctx.tabs.reads._wants


def test_a_query_the_draft_cannot_say_is_shown_as_written_and_runs_as_it_is(harness, tmp_path):
    from cendat.contracts import Clause, Query, Target, Variables
    from cendat.testing.world import ACS5_2023, COUNTY as WORLD_COUNTY, LARGE_2023

    ctx, window = harness.launch(tmp_path, SERVICE)
    query = Query(targets=(Target(product=ACS5_2023, level=WORLD_COUNTY, measures=Variables(names=("B01001_001E",))),
                           Target(product=LARGE_2023, level=WORLD_COUNTY, measures=Variables(names=("B00001_001E",)))),
                  scope=(Clause(where={"state": "06"}),))
    tab = ctx.tabs.open(query, "Two products")
    page = window.views[tab.id].page
    pane = page.query_pane
    harness.pump(lambda: pane.fixed.isVisible())
    assert tab.pane.fixed == query and "2 products" in pane.notice.text.text()
    assert not pane.fields["product"].isVisible() and "acs/acs5, test/large" == pane.fixed_lines["product"].text()
    harness.pump(lambda: page.run_button.isEnabled())
    page.run_button.click()
    harness.pump(lambda: not tab.running and tab.facts is not None)
    assert tab.controller.held.result.query == query
    pane.fixed_new.click()
    harness.pump(lambda: pane.fields["product"].isVisible() and tab.pane.fixed is None)


def test_a_product_list_that_cannot_be_read_is_shown_at_product_with_try_again(harness, tmp_path):
    from cendat.testing.harness import Fault

    ctx, window = harness.launch(tmp_path, SERVICE)
    fault = harness.transport.inject(Fault("metadata", "fail_final"))
    tab = ctx.tabs.active
    view = window.views[tab.id]
    view.home.new_query.click()
    harness.pump(lambda: view.page is not None)
    pane = view.page.query_pane
    fb = pane.fields["product"]
    harness.pump(lambda: fb.failure_row.isVisible())
    assert fb.failure.text().startswith("The list of products could not be read: ")
    assert fb.retry.isVisible() and fb.retry.text() == "Try again"
    fault.lift()
    fb.retry.setFocus()
    QTest.keyClick(fb.retry, Qt.Key.Key_Space)
    harness.pump(lambda: not fb.failure_row.isVisible() and ctx.tabs.reads.get(("products",)) is not None)
    type_and_take(harness, pane, "product", "acs5", lambda v: v == "acs/acs5")


def test_levels_that_cannot_be_read_are_shown_at_levels(harness, tmp_path):
    from cendat.testing.harness import Fault
    from cendat.testing.world import ACS5_2022

    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    fault = harness.transport.inject(Fault("metadata", "fail_final", product=ACS5_2022))
    ctx.tabs.edit_draft(tab, Draft(dataset="acs/acs5", vintages=(2022,), levels=(COUNTY,), variables=("B01001_001E",)))
    fb = pane.fields["levels"]
    harness.pump(lambda: fb.failure_row.isVisible())
    assert "acs/acs5 2022 could not be read" in fb.failure.text()
    fault.lift()
    fb.retry.click()
    harness.pump(lambda: not fb.failure_row.isVisible() and tab.pane.compiled.waiting == ())


def test_an_untouched_pane_says_what_is_missing_quietly_and_urgently_once_asked(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    needs = [pane.fields[f].need for f in ("product", "vintages", "levels", "within", "variables")]
    assert all(n.isVisible() and n.property("need") == "quiet" for n in needs)
    assert pane.why.text() == "Choose a product"
    ctx.tabs.edit_draft(tab, Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,)))
    harness.pump(lambda: pane.fields["within"].need.property("need") == "urgent")  # the level needs a state
    assert pane.fields["variables"].need.property("need") == "quiet"
    pane.plan_button.click()  # asked for a preview of an incomplete query
    harness.pump(lambda: pane.fields["variables"].need.property("need") == "urgent")
    assert "once the query is complete" in pane.plan_detail.text()
    assert ctx.tabs.run(tab) is False and "cannot run yet" in tab.message


def test_a_state_opens_its_county_list_directly_under_its_chip(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    ctx.tabs.edit_draft(tab, Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,)).add_state("10").add_state("44"))
    fb = pane.fields["within"]
    harness.pump(lambda: fb.chip(("state", "10")) is not None)
    fb.chip(("state", "10")).button.click()
    harness.pump(lambda: pane.county_box.isVisible())
    de, ri = fb.chip(("state", "10")), fb.chip(("state", "44"))
    box_ = pane.county_box
    assert box_.parent() is fb.chips and de.geometry().bottom() < box_.geometry().top() < ri.geometry().top()
    assert box_.mapTo(fb, box_.rect().bottomLeft()).y() < fb.input.geometry().top()  # above the input
    assert pane.county_list.count() == 3
    assert pane.county_list.height() < 180  # sized to its three counties, no empty box
    pane.county_list.item(1).setCheckState(Qt.CheckState.Unchecked)
    harness.pump(lambda: tab.pane.draft.scope.state("10").counties == ("001", "005"))
    fb.chip(("state", "10")).button.click()  # closed again
    harness.pump(lambda: not pane.county_box.isVisible())


def test_more_than_eight_states_fold_and_unfold(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,))
    for code in ("01", "02", "04", "05", "06", "08", "09", "10", "11", "12"):
        d = d.add_state(code)
    ctx.tabs.edit_draft(tab, d)
    fb = pane.fields["within"]
    harness.pump(lambda: len(fb.widgets) == 6)
    assert pane.states_more.isVisible() and pane.states_more.text() == "and 4 more"
    pane.states_more.click()
    harness.pump(lambda: len(fb.widgets) == 10 and pane.states_more.text() == "fewer")
    pane.states_more.click()
    harness.pump(lambda: len(fb.widgets) == 6)


def test_the_divider_is_dragged_within_its_minimums_and_kept_through_the_session(harness, tmp_path):
    from PySide6.QtCore import QPoint

    ctx, window, tab, page = new_query(harness, tmp_path)
    splitter = page.splitter
    handle = splitter.handle(1)
    left, right = splitter.widget(0), splitter.widget(1)
    assert left.minimumWidth() > 0 and right.minimumWidth() > 0
    start = handle.rect().center()
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(handle, start + QPoint(120, 0))
    QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=start + QPoint(120, 0))
    harness.pump(lambda: "split" in tab.view)
    moved = tab.view["split"]
    assert moved == splitter.sizes()[0] and moved > 330
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=handle.rect().center())
    QTest.mouseMove(handle, handle.rect().center() - QPoint(2000, 0))
    QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=handle.rect().center() - QPoint(2000, 0))
    assert splitter.sizes()[0] >= left.minimumWidth()  # never past its minimum
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=handle.rect().center())
    QTest.mouseMove(handle, handle.rect().center() + QPoint(moved - splitter.sizes()[0], 0))
    QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=handle.rect().center() + QPoint(moved - splitter.sizes()[0], 0))
    kept = tab.view["split"]
    harness.quit(window)
    ctx2, window2 = harness.launch(tmp_path, SERVICE)
    (back,) = ctx2.tabs.tabs
    assert back.view.get("split") == kept
    assert window2.views[back.id].page.splitter.sizes()[0] == kept


def _focus_walk(harness, start, steps, key, modifier=Qt.KeyboardModifier.NoModifier):
    from PySide6.QtWidgets import QApplication

    seen = []
    widget = start
    for _ in range(steps):
        QTest.keyClick(widget, key, modifier)
        harness.app.processEvents()
        widget = QApplication.focusWidget()
        seen.append(widget)
    return seen


def test_tab_and_shift_tab_walk_the_whole_pane_in_order(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,), variables=("B01001_001E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    harness.pump(lambda: page.run_button.isEnabled())
    f = pane.fields
    landmarks = [f["product"].input, f["vintages"].input, f["levels"].input, f["within"].input, f["variables"].input,
                 pane.attributes_check, pane.names_check, pane.geoids_check, pane.plan_button, page.run_button]
    first = f["product"].chip(("product",)).remove
    first.setFocus()
    forward = _focus_walk(harness, first, 30, Qt.Key.Key_Tab)
    positions = [forward.index(w) for w in landmarks]
    assert positions == sorted(positions), [w.objectName() or w.accessibleName() for w in forward]
    assert f["vintages"].chip(("toggle", 2023)) in forward[:positions[1]]  # the toggles before the input
    page.run_button.setFocus()
    back = _focus_walk(harness, page.run_button, positions[-1] + 1, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
    assert [w for w in back if w in landmarks] == list(reversed(landmarks[:-1]))
    # Operable from the keyboard: Space on a checkbox and on Request plan.
    pane.names_check.setFocus()
    QTest.keyClick(pane.names_check, Qt.Key.Key_Space)
    harness.pump(lambda: tab.pane.draft.options.names is False)
    pane.plan_button.setFocus()
    QTest.keyClick(pane.plan_button, Qt.Key.Key_Space)
    harness.pump(lambda: pane.plan_detail.isVisible())


def test_every_focusable_control_of_the_pane_has_an_accessible_name(harness, tmp_path):
    from PySide6.QtWidgets import QAbstractButton

    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(COUNTY,), variables=("B01001_003E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    harness.pump(lambda: pane.kept.isVisible())
    pane.fields["within"].chip(("state", "10")).button.click()
    harness.pump(lambda: pane.county_box.isVisible())
    unnamed = []
    for w in pane.findChildren(QWidget):
        if w.focusPolicy() == Qt.FocusPolicy.NoFocus or not w.isVisibleTo(pane):
            continue
        text = w.text() if isinstance(w, QAbstractButton) else ""
        if not (w.accessibleName() or text):
            unnamed.append(f"{type(w).__name__} {w.objectName()}")
    assert not unnamed, unnamed


def test_escape_in_the_product_change_dialog_keeps_the_current_product(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(COUNTY,), variables=("B01001_003E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    type_and_take(harness, pane, "product", "test/large", lambda v: v == "test/large")
    harness.pump(lambda: pane.dialog is not None and pane.dialog.isVisible())
    dialog = pane.dialog
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    harness.pump(lambda: pane.dialog is None and not dialog.isVisible())
    assert tab.pane.draft == d and tab.pane.asking is None


def test_chips_change_one_at_a_time_and_many_are_made_over_a_few_turns(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,), variables=("B01001_001E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    fb = pane.fields["within"]
    harness.pump(lambda: fb.chip(("state", "10")) is not None and not fb.settling)
    chip, made = fb.chip(("state", "10")), fb.made
    ctx.tabs.edit_draft(tab, tab.pane.draft.add_county("10", "001"))  # the chip's text changes: kept, updated
    harness.pump(lambda: "Kent" in chip.button.text())
    assert fb.chip(("state", "10")) is chip and fb.made == made
    many = tab.pane.draft
    for code in ("01", "02", "04", "05", "06", "08", "09"):
        many = many.add_state(code)
    ctx.tabs.edit_draft(tab, many)
    harness.pump(lambda: not fb.settling and len(fb.widgets) == 8)
    assert fb.chip(("state", "10")) is chip and fb.made == made + 7  # only the new ones were made
    assert [w.spec.key[1] for w in fb.widgets] == ["10", "01", "02", "04", "05", "06", "08", "09"]


@pytest.mark.parametrize("variables, vintages, outcome", [
    (("B01001_001E",), (2023,), "clean"),
    (("B99999_001E",), (2023,), "issue"),
    (("B01001_003E",), (2022, 2023), "kept"),
])
def test_run_is_held_while_the_check_is_in_flight_and_then_acts_on_what_it_found(harness, tmp_path, variables,
                                                                                  vintages, outcome):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    engine = ctx.engine
    engine.check_gate.clear()
    engine.check_entered.clear()
    try:
        d = Draft(dataset="acs/acs5", vintages=vintages, levels=(COUNTY,), variables=variables).add_state("10")
        ctx.tabs.edit_draft(tab, d)
        harness.pump(lambda: engine.check_entered.is_set() and tab.query is not None)
        harness.pump(lambda: pane.check_line.text().startswith("Checking…"))
        assert not page.run_button.isEnabled() and tab.pane.checking
        page.run_button.click()  # disabled: nothing happens
        assert not tab.running and ctx.engine.names().count("start") == 0
    finally:
        engine.check_gate.set()
    harness.pump(lambda: not tab.pane.checking and tab.pane.check.status in (CLEAN, ISSUES))
    harness.pump(lambda: not pane.check_line.text().startswith("Checking…"))
    if outcome == "issue":
        assert not page.run_button.isEnabled() and "B99999_001E" in pane.why.text()
        return
    harness.pump(lambda: page.run_button.isEnabled())
    if outcome == "kept":
        assert pane.kept.isVisible()
    page.run_button.click()
    harness.pump(lambda: not tab.running and tab.facts is not None)
    assert tab.badge == COMPLETE
