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

#: The status of a preview the service refused for the key (absent before
#: the pane told a refused key from a missing one).
KEY_REFUSED = "keyrefused"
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
    # A new chip may be made in a later turn of the event loop (the chips'
    # time budget): wait until the field has made them all.
    harness.pump(lambda: not fb.settling and len(fb.widgets) == 2)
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
    key = ("variables", "acs/acs5", 2023)
    # The service's own read of these variables has arrived (a read still
    # in flight would replace the index put in its place below).
    harness.pump(lambda: reads.get(key) is not None and not reads.pending(key))
    reads._cache[key] = index  # what the service said, as if it said this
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
    assert pane2.fields["variables"].need.text() == "Choose a table or a variable"
    # The vintages show as the family's toggles once the product list (a
    # read of its own, not the one the reason came from) has arrived.
    vintages = pane2.fields["vintages"]
    harness.pump(lambda: ctx2.tabs.reads.get(("products",)) is not None and not vintages.settling
                 and any(s.kind == "toggle" for s in vintages.specs))
    assert [s.text for s in vintages.specs if s.checked] == ["2022", "2023"]


def test_a_restored_pane_shows_its_vintages_as_chosen_while_the_product_list_is_read(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    half = Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(COUNTY,)).add_county("10", "001")
    ctx.tabs.edit_draft(tab, half)
    harness.quit(window)
    ctx2 = harness.context(tmp_path, SERVICE)
    gate, entered = ctx2.engine.hold_catalog("products")
    try:
        window2 = harness.window(ctx2)
        harness.pump(lambda: ctx2.tabs.restored and ctx2.tabs.tabs)
        (back,) = ctx2.tabs.tabs
        page2 = window2.views[back.id].page
        pane2 = page2.query_pane
        vintages = pane2.fields["vintages"]
        harness.pump(lambda: entered.is_set() and "Choose a table or a variable" in pane2.why.text()
                     and len(vintages.widgets) == 2 and not vintages.settling)
        # Held: the product list has not arrived. The chosen vintages are
        # shown as chosen (each with its remove control), not as unticked
        # toggles, and nothing can run.
        assert ctx2.tabs.reads.get(("products",)) is None
        assert [(s.key, s.text, s.remove) for s in vintages.specs] == [
            (("vintage", 2022), "2022", "Remove 2022"), (("vintage", 2023), "2023", "Remove 2023")]
        assert [w.text_label.full for w in vintages.widgets] == ["2022", "2023"]
        assert back.pane.draft == half and not page2.run_button.isEnabled()
    finally:
        gate.set()
    harness.pump(lambda: ctx2.tabs.reads.get(("products",)) is not None and not vintages.settling
                 and any(s.kind == "toggle" for s in vintages.specs))
    assert [s.text for s in vintages.specs if s.checked] == ["2022", "2023"]
    assert back.pane.draft == half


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


def test_the_preview_with_a_key_the_service_refuses_says_so_and_offers_the_key_dialog(harness, tmp_path):
    from cendat.engine import Credential
    from cendat.testing import TEST_KEY

    refused = "Zx9" * 10 + "Q1"  # a key of the right shape the fake service does not know
    ctx, window, tab, page = new_query(harness, tmp_path, credential=Credential(refused), accepted_keys={TEST_KEY})
    pane = page.query_pane
    # The tracts of this product are found by listing places first: a keyed request.
    d = Draft(dataset="test/listed", vintages=(2023,), levels=(TRACT,), variables=("B01001_001E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    harness.pump(lambda: tab.pane.check.status == CLEAN)
    pane.plan_button.click()
    harness.pump(lambda: tab.pane.preview.status == KEY_REFUSED and pane.plan_key.isVisible())
    text = pane.plan_detail.text()
    assert text == "The Census API refused the key in use, so the plan could not be made: enter another key to see it."
    assert refused not in text and "enter a key" not in text and "credential" not in text
    pane.plan_key.click()
    harness.pump(lambda: window.key_dialog is not None and window.key_dialog.isVisible())
    window.key_dialog.reject()


def test_a_preview_whose_list_of_places_could_not_be_read_says_first_that_it_is_incomplete(harness, tmp_path):
    from cendat.testing.harness import Fault

    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    # The tracts of this product are found by listing places first.
    d = Draft(dataset="test/listed", vintages=(2023,), levels=(TRACT,), variables=("B01001_001E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    harness.pump(lambda: tab.pane.check.status == CLEAN)
    harness.transport.inject(Fault("lookup", "fail_final"))
    pane.plan_button.click()
    harness.pump(lambda: tab.pane.preview.status == READY and pane.plan_detail.isVisible())
    assert tab.pane.preview.summary.lookups_failed == 1
    lines = pane.plan_detail.text().splitlines()
    assert lines[0] == ("This preview is incomplete: 1 list of places could not be read, so the requests for the "
                        "places in it are not counted.")
    assert lines[1].startswith("0 requests could be planned without it") and "planned." not in lines[1]
    assert lines[-1].startswith("Note: ") and not pane.plan_key.isVisible()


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
    harness.pump(lambda: fb.chip(("state", "10")) is not None and fb.chip(("state", "44")) is not None
                 and not fb.settling)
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
    # The vintages' toggles come from the product list, a read of its own,
    # and chips may be made over a few turns: wait for the toggle the walk
    # passes, and for every field to have made its chips.
    harness.pump(lambda: ctx.tabs.reads.get(("products",)) is not None
                 and f["vintages"].chip(("toggle", 2023)) is not None and not any(fb.settling for fb in f.values()))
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


def test_chips_left_for_later_turns_all_arrive_and_join_the_focus_order(harness, tmp_path, monkeypatch):
    from cendat_gui.workbench import fields

    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    fb = pane.fields["within"]
    ctx.tabs.edit_draft(tab, Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,)).add_state("10"))
    harness.pump(lambda: fb.chip(("state", "10")) is not None and not fb.settling)
    monkeypatch.setattr(fields, "CHIP_BUDGET", -1.0)  # as on a slow machine: one new chip a turn
    many = tab.pane.draft
    for code in ("01", "02", "04", "05", "06", "08", "09"):
        many = many.add_state(code)
    ctx.tabs.edit_draft(tab, many)
    assert fb.settling  # one made now, the rest in later turns
    harness.pump(lambda: not fb.settling and len(fb.widgets) == 8)
    chain = pane.focus_chain()
    assert all(w.button in chain for w in fb.widgets)
    assert pane._chain == tuple(id(w) for w in chain)  # the focus order was set after the last chip


def test_a_field_deleted_while_its_chips_wait_for_a_later_turn_gets_no_call(harness, monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    from cendat_gui.workbench import fields

    monkeypatch.setattr(fields, "CHIP_BUDGET", -1.0)  # one new chip a turn
    owner = SimpleNamespace(key=None, remove=None, press=None, typed=None, take=None, retry=None, made=[])
    owner.chips_made = owner.made.append
    fb = fields.FieldBox("within", "Within", "Type a state", owner)
    fb.set_chips([fields.ChipSpec(("state", c), c, f"state {c}", remove=f"Remove {c}") for c in ("01", "02", "04")])
    assert fb.settling and len(fb.widgets) == 1
    fb.deleteLater()
    QApplication.sendPostedEvents(fb, QEvent.Type.DeferredDelete)  # gone before the next turn (its tab closed)
    harness.app.processEvents()
    harness.app.processEvents()
    assert not harness.errors and owner.made == []  # nothing was called on the deleted field


def _listed_draft():
    # The tracts of this product are found by listing places first: a keyed request.
    return Draft(dataset="test/listed", vintages=(2023,), levels=(TRACT,), variables=("B01001_001E",)).add_state("10")


def _enter_key(harness, window, key):
    dialog = window.open_key_dialog()
    harness.pump(lambda: dialog.isVisible())
    dialog.field.setText(key)
    dialog.save_button.click()
    return dialog


def _open_plan(harness, ctx, tab, pane, status):
    ctx.tabs.edit_draft(tab, _listed_draft())
    harness.pump(lambda: tab.pane.check.status == CLEAN)
    pane.plan_button.click()
    harness.pump(lambda: tab.pane.preview.status == status and pane.plan_key.isVisible())


def test_a_refused_key_replaced_makes_the_open_preview_again(harness, tmp_path):
    from cendat.engine import Credential
    from cendat.testing import TEST_KEY

    refused = "Zx9" * 10 + "Q1"
    ctx, window, tab, page = new_query(harness, tmp_path, credential=Credential(refused), accepted_keys={TEST_KEY})
    pane = page.query_pane
    _open_plan(harness, ctx, tab, pane, KEY_REFUSED)
    engine = ctx.engine
    engine.plan_gate.clear()
    engine.plan_entered.clear()
    try:
        _enter_key(harness, window, TEST_KEY)
        # Made again without touching the disclosure: held at the plan.
        harness.pump(lambda: engine.plan_entered.is_set() and tab.pane.preview.status == "running"
                     and pane.plan_detail.text().startswith("Planning"))
        assert pane.plan_button.isChecked() and not pane.plan_key.isVisible()
    finally:
        engine.plan_gate.set()
    harness.pump(lambda: tab.pane.preview.status == READY and "planned" in pane.plan_detail.text())
    assert pane.plan_button.isChecked()
    texts = [pane.plan_detail.text()] + [w.text() for w in pane.findChildren(QLabel)]
    assert not any(TEST_KEY in t or refused in t for t in texts)


def test_a_key_entered_makes_the_open_preview_and_removing_it_keeps_the_plan(harness, tmp_path):
    from cendat.testing import TEST_KEY

    ctx, window, tab, page = new_query(harness, tmp_path, keyed=False)
    pane = page.query_pane
    _open_plan(harness, ctx, tab, pane, NO_KEY)
    engine = ctx.engine
    engine.plan_gate.clear()
    engine.plan_entered.clear()
    try:
        _enter_key(harness, window, TEST_KEY)
        harness.pump(lambda: engine.plan_entered.is_set() and tab.pane.preview.status == "running")
        assert pane.plan_button.isChecked()
    finally:
        engine.plan_gate.set()
    harness.pump(lambda: tab.pane.preview.status == READY and "planned" in pane.plan_detail.text())
    made = pane.plan_detail.text()
    plans = engine.names().count("plan")
    epoch = ctx.key_epoch
    ctx.remove_key()
    harness.pump(lambda: ctx.key_epoch > epoch and not ctx.has_key() and ctx.jobs.idle)
    assert tab.pane.preview.status == READY and pane.plan_detail.text() == made  # a made plan stays
    assert engine.names().count("plan") == plans
    assert not any(TEST_KEY in w.text() for w in pane.findChildren(QLabel))


def test_a_key_entered_makes_the_open_previews_of_every_tab_again(harness, tmp_path):
    from cendat.testing import TEST_KEY

    ctx, window, tab, page = new_query(harness, tmp_path, keyed=False)
    pane = page.query_pane
    _open_plan(harness, ctx, tab, pane, NO_KEY)
    other = window.new_tab()
    oview = window.views[other.id]
    harness.pump(lambda: oview.home is not None)
    oview.home.new_query.click()
    harness.pump(lambda: oview.page is not None)
    opane = oview.page.query_pane
    _open_plan(harness, ctx, other, opane, NO_KEY)
    _enter_key(harness, window, TEST_KEY)
    harness.pump(lambda: tab.pane.preview.status == READY and other.pane.preview.status == READY)
    harness.pump(lambda: "planned" in pane.plan_detail.text() and "planned" in opane.plan_detail.text())


def test_a_chip_never_shows_its_identifier_twice(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2023,), levels=(COUNTY,),
              variables=("B01001_001E", "B01001_002E", "B01001_003E")).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    product = ProductRef(dataset="acs/acs5", vintage=2023)
    index = VariableIndex([
        VariableRecord(product=product, name="B01001_001E", label="Estimate!!Total:"),  # says more
        VariableRecord(product=product, name="B01001_002E", label="Estimate!!B01001_002E"),  # only the identifier
        VariableRecord(product=product, name="B01001_003E", label=""),  # no label
    ])
    reads = ctx.tabs.reads
    key = ("variables", "acs/acs5", 2023)
    # The service's own read of these variables has arrived (a read still
    # in flight would replace the index put in its place below).
    harness.pump(lambda: reads.get(key) is not None and not reads.pending(key))
    reads._cache[key] = index
    window.views[tab.id].refresh()
    fb = pane.fields["variables"]
    harness.pump(lambda: not fb.settling and len(fb.widgets) == 3)

    def shown(name):
        chip = fb.chip(("variable", name))
        return [chip.code_label.text()] + ([chip.text_label.full] if chip.text_label is not None else [])

    assert shown("B01001_001E") == ["B01001_001E", "Total"]
    assert shown("B01001_002E") == ["B01001_002E"] and shown("B01001_003E") == ["B01001_003E"]
    from cendat_gui.shell.widgets import plain_tip

    assert fb.chip(("variable", "B01001_003E")).toolTip() == plain_tip("B01001_003E")


def test_a_chip_kept_where_available_without_a_label_shows_its_identifier_once(harness, tmp_path):
    ctx, window, tab, page = new_query(harness, tmp_path)
    pane = page.query_pane
    d = Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(COUNTY,), variables=("B01001_003E",)).add_state("10")
    ctx.tabs.edit_draft(tab, d)
    fb = pane.fields["variables"]
    # The fake service labels it only with its identifier ("Estimate!!B01001_003E").
    harness.pump(lambda: pane.kept.isVisible() and ctx.tabs.reads.get(("variables", "acs/acs5", 2023)) is not None
                 and not fb.settling and fb.chip(("variable", "B01001_003E")) is not None
                 and "only" in fb.chip(("variable", "B01001_003E")).spec.text)
    chip = fb.chip(("variable", "B01001_003E"))
    assert (chip.code_label.text(), chip.text_label.full) == ("B01001_003E", "2023 only")


def test_a_chip_too_wide_for_its_row_elides_its_label_and_keeps_it_whole_elsewhere(harness):
    from types import SimpleNamespace

    from cendat_gui.workbench import fields

    owner = SimpleNamespace(key=None, remove=None, press=None, typed=None, take=None, retry=None)
    fb = fields.FieldBox("variables", "Variables", "Type", owner)
    fb.resize(220, 200)
    fb.show()
    whole = "Median household income in the past 12 months"
    fb.set_chips([fields.ChipSpec(("variable", "B00002_001E"), "B00002_001E", whole, kind="variable",
                                  remove="Remove B00002_001E from the query", tip=whole)])
    chip = fb.widgets[0]
    harness.pump(lambda: chip.text_label.text() != whole)
    shown = chip.text_label.text()
    assert shown.endswith("…") and whole.startswith(shown[:-1])
    metrics = chip.text_label.fontMetrics()
    assert metrics.horizontalAdvance(shown) <= chip.text_label.contentsRect().width()  # drawn whole, not clipped
    assert chip.geometry().right() <= fb.chips.width()
    assert chip.text_label.full == whole and chip.text_label.accessibleName() == whole
    from cendat_gui.shell.widgets import plain_tip

    assert chip.toolTip() == plain_tip(whole) and chip.accessibleName() == f"B00002_001E {whole}"
    fb.hide()
    fb.deleteLater()


def test_a_long_plan_scrolls_in_its_own_area_and_the_fields_keep_their_room(harness, tmp_path):
    from cendat.testing.harness import Fault

    from cendat_gui.theme.tokens import METRICS

    ctx, window, tab, page = new_query(harness, tmp_path)
    window.resize(METRICS["window_min_width"], METRICS["window_min_height"])
    pane = page.query_pane
    ctx.tabs.edit_draft(tab, _listed_draft().add_state("44"))  # two lists of places, both failing: a long plan
    harness.pump(lambda: tab.pane.check.status == CLEAN)
    harness.transport.inject(Fault("lookup", "fail_final"))
    pane.plan_button.click()
    harness.pump(lambda: tab.pane.preview.status == READY and pane.plan_scroll.isVisible())
    assert window.height() == METRICS["window_min_height"]
    bar = pane.plan_scroll.verticalScrollBar()

    def laid_out():
        return (pane.plan_scroll.height() <= METRICS["plan_max"] and bar.maximum() > 0
                and pane.scroll.height() >= METRICS["query_fields_min"])

    harness.pump(laid_out)  # a long plan: its area is bounded and scrolls; the fields keep their minimum
    assert pane.plan_detail.heightForWidth(pane.plan_scroll.viewport().width()) > METRICS["plan_max"]
    run = page.run_button
    assert run.isVisible() and run.mapTo(window, run.rect().bottomLeft()).y() <= window.height()
    assert pane.foot.geometry().bottom() <= pane.height()
    # A short plan takes only the room its text needs.
    pane.plan_button.click()
    harness.transport.lift_all()
    ctx.tabs.edit_draft(tab, tab.pane.draft.add_variable("B01001_002E"))
    harness.pump(lambda: tab.pane.check.status == CLEAN)
    pane.plan_button.click()
    harness.pump(lambda: tab.pane.preview.status == READY and pane.plan_scroll.isVisible() and bar.maximum() == 0
                 and pane.plan_scroll.height() < METRICS["plan_max"])
