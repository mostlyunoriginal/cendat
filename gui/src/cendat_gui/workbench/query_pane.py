"""The query pane: build a query by typing, see why it cannot run, preview
its plan, run it. Qt.

A panel (made with the context and the tab, one ``refresh(update)``) over
the tab's :class:`~cendat_gui.draft.tabdraft.TabDraft`. Five fields
(Product, Vintages, Geography levels, Within, Variables), each filled by
typing with suggestions (:mod:`cendat_gui.workbench.fields`); what is still
needed and the engine's check said at the field where it can be fixed; the
names kept where available, with "Drop" beside them; an "Options" line; and
the foot: the first reason the query cannot run, "Request plan" (closed by
default; opening it previews the plan as a job), and Run, Run again,
Cancel and Retry as the tab's page offered them.

Every edit goes through :meth:`cendat_gui.tabs.Tabs.edit_draft`. Nothing
here reads the catalog, checks or plans on the window's thread: suggestions
over a product's variables are matched on a job (the newest keystroke
wins), the other fields' lists are small and matched here. A query from a
file the draft cannot say is shown read-only, as written, and runs as it
is.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox, QFrame, QListWidget, QListWidgetItem, QScrollArea, QWidget

from ..draft import places
from ..draft.compile import kept_text
from ..draft.model import NATION, OTHER, STATES, Draft
from ..draft.suggest import (
    search_variables,
    suggest_levels,
    suggest_products,
    suggest_vintages,
    suggest_within,
)
from ..draft.tabdraft import FAILED, ISSUES, KEY_REFUSED, NO_KEY, READY, RUNNING
from ..draft.words import needed, plan_lines, within_summary
from ..errors import issues_by_field
from ..jobs import Outcome
from ..querytext import describe_query
from ..shell.widgets import Notice, box, button, label, plain_tip
from ..theme.tokens import METRICS
from .change_dialog import ChangeDialog
from .fields import ChipSpec, FieldBox

TITLES = {
    "product": ("Product", "Type a path (acs/acs5) or words (5-year)"),
    "vintages": ("Vintages", "Type a year, or 2019-2023"),
    "levels": ("Geography levels", "Type a level (tract) or a code (140)"),
    "within": ("Within", "Type a state, a county, or “United States”"),
    "variables": ("Variables", "Type an identifier (B19013_001E) or words"),
}
#: How many of a family's vintages show as toggle chips; how many states
#: show before the list folds.
SHOWN_VINTAGES = 8
FOLD_STATES = 8
FOLDED_STATES = 6
#: What the request plan says when there is no key, and when the service
#: refused the key in use; both offer the key button beside them.
PLAN_NO_KEY = "A preview sends keyed requests that list places: enter a key to see it. Preview is never required."
PLAN_KEY_REFUSED = "The Census API refused the key in use, so the plan could not be made: enter another key to see it."


class QueryPane(QWidget):
    """See the module docstring. ``run(tab)`` and ``ask_key(tab)`` are the
    window's; ``cancel`` and ``retry`` go to the tabs."""

    key = "query"

    def __init__(self, ctx: Any, tab: Any, *, run: Optional[Callable[[Any], Any]] = None,
                 ask_key: Optional[Callable[[Any], Any]] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.tab = tab
        self._run = run
        self._ask_key = ask_key
        self.setObjectName("queryFields")
        self.open_state: Optional[str] = None
        self.all_states = False
        self.dialog: Optional[ChangeDialog] = None
        self._search_op = 0
        self._search_job: Any = None
        self._search_started: dict = {}
        #: Keystroke-to-list times of variable suggestions, in seconds (measured).
        self.latencies: list = []
        self.refreshes = 0
        self._shown_once = False
        outer = box("v", spacing=None, parent=self)

        self.undo = QFrame()
        self.undo.setObjectName("undoNotice")
        urow = box("h", spacing="gap", parent=self.undo)
        urow.setContentsMargins(METRICS["gap"], METRICS["gap"] // 2, METRICS["gap"], METRICS["gap"] // 2)
        self.undo_text = label("", wrap=True, name="undoText")
        urow.addWidget(self.undo_text, 1)
        self.undo_button = button("Undo", name="undoButton", role="link")
        self.undo_button.setAccessibleName("Undo the change of product")
        self.undo_button.clicked.connect(self._undo)
        self.undo_dismiss = button("Dismiss", name="undoDismiss", role="link")
        self.undo_dismiss.clicked.connect(self._dismiss_undo)
        urow.addWidget(self.undo_button)
        urow.addWidget(self.undo_dismiss)
        self.undo.hide()
        outer.addWidget(self.undo)
        self.notice = Notice("paneNotice")
        outer.addWidget(self.notice)

        self.scroll = QScrollArea()
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll.setAccessibleName("Query fields")
        self.scroll.setObjectName("queryScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setMinimumHeight(METRICS["query_fields_min"])
        inner = QWidget()
        inner.setObjectName("queryFieldsInner")
        self.scroll.setWidget(inner)
        col = box("v", spacing=None, parent=inner)
        self.fields: dict = {}
        for key, (title, hint) in TITLES.items():
            fb = FieldBox(key, title, hint, self)
            self.fields[key] = fb
            col.addWidget(fb)
        self._build_vintage_extra()
        self._build_within_extra()
        self._build_variables_extra()
        self.kept = QFrame()
        self.kept.setObjectName("keptNotice")
        self.kept_rows = box("v", spacing="chip_gap", parent=self.kept)
        self.kept_rows.setContentsMargins(METRICS["gap"], METRICS["gap"], METRICS["gap"], METRICS["gap"])
        self.kept.hide()
        kept_wrap = box("v")
        kept_wrap.setContentsMargins(METRICS["field_pad"], METRICS["gap"], METRICS["field_pad"], 0)
        kept_wrap.addWidget(self.kept)
        col.addLayout(kept_wrap)
        self._kept_texts: tuple = ()
        self.drop_buttons: list = []
        self.options = QWidget()
        self.options.setObjectName("optionsLine")
        orow = box("v", spacing="chip_gap", parent=self.options)
        orow.setContentsMargins(METRICS["field_pad"], METRICS["gap"], METRICS["field_pad"], METRICS["gap"])
        orow.addWidget(label("Options", name="qfh-options", qfh=True))
        self.names_check = QCheckBox("Names of places")
        self.names_check.setObjectName("optNames")
        self.geoids_check = QCheckBox("Geography identifiers")
        self.geoids_check.setObjectName("optGeoids")
        self.names_check.toggled.connect(lambda on: self._option(names=on))
        self.geoids_check.toggled.connect(lambda on: self._option(geoids=on))
        orow.addWidget(self.names_check)
        orow.addWidget(self.geoids_check)
        col.addWidget(self.options)
        self.options_issue = label("", wrap=True, issue=True, name="issue-options")
        self.options_issue.hide()
        col.addWidget(self.options_issue)
        # A query the draft cannot say: shown as written.
        self.fixed = QFrame()
        self.fixed.setObjectName("fixedQuery")
        fcol = box("v", spacing="gap", parent=self.fixed)
        fcol.setContentsMargins(METRICS["field_pad"], METRICS["pad"], METRICS["field_pad"], METRICS["pad"])
        self.fixed_lines: dict = {}
        for k, title in (("product", "Product"), ("vintages", "Vintages"), ("geographies", "Geographies"),
                         ("variables", "Variables")):
            fcol.addWidget(label(title, small=True, muted=True))
            line = label("", wrap=True, selectable=True, name=f"fixed-{k}")
            fcol.addWidget(line)
            self.fixed_lines[k] = line
        self.fixed_new = button("Start a new query in this tab", name="fixedNew")
        self.fixed_new.clicked.connect(lambda: self._edit(Draft()))
        fcol.addWidget(self.fixed_new)
        self.fixed.hide()
        col.addWidget(self.fixed)
        col.addStretch(1)
        outer.addWidget(self.scroll, 1)
        self._build_foot(outer)
        self._warm()
        self.refresh()

    # ------------------------------------------------------------------ building

    def _warm(self) -> None:
        """Make and polish one chip of each kind while the page is made, so
        that the style sheet's rules for them are matched once here and not
        in the turn that shows the first chip a user takes."""
        holder = self.fields["product"].chips
        for spec in (ChipSpec(("warm",), "x", "x", remove="x"), ChipSpec(("warm",), "", "x", kind="toggle", action="x"),
                     ChipSpec(("warm",), "x", "x", kind="variable", remove="x"),
                     ChipSpec(("warm",), "x", "x", remove="x", action="x")):
            chip = self.fields["product"]._make(spec)
            chip.setParent(holder)
            chip.hide()
            chip.ensurePolished()
            for child in chip.findChildren(QWidget):
                child.ensurePolished()
            chip.hide()
            chip.setParent(None)
            chip.deleteLater()

    def _build_vintage_extra(self) -> None:
        self.vintage_more = label("", small=True, muted=True, name="vintageMore")
        self.vintage_more.hide()
        self.fields["vintages"].extra.addWidget(self.vintage_more)

    def _build_within_extra(self) -> None:
        fb = self.fields["within"]
        self.states_more = button("", name="withinMore", role="link")
        self.states_more.clicked.connect(self._toggle_all_states)
        self.states_more.hide()
        fb.extra.addWidget(self.states_more)
        self.other_text = label("", wrap=True, selectable=True, mono=True, name="withinOther")
        self.other_text.hide()
        fb.extra.addWidget(self.other_text)
        self.other_replace = button("Replace these clauses", name="withinReplace", role="link")
        self.other_replace.clicked.connect(lambda: self._edit(self.tab.pane.draft.clear_scope()))
        self.other_replace.hide()
        fb.extra.addWidget(self.other_replace)
        self.county_box = QWidget(fb.chips)
        self.county_box.setObjectName("countyBox")
        ccol = box("v", spacing="chip_gap", parent=self.county_box)
        self.every_county = QCheckBox("Every county")
        self.every_county.setObjectName("everyCounty")
        self.every_county.toggled.connect(self._every_county)
        ccol.addWidget(self.every_county)
        self.county_list = QListWidget()
        self.county_list.setObjectName("countyList")
        self.county_list.setProperty("role", "counties")
        self.county_list.setAccessibleName("Counties")
        self.county_list.itemChanged.connect(self._county_ticked)
        ccol.addWidget(self.county_list)
        self.county_source = label(places.source_text(), small=True, muted=True, wrap=True, name="countySource")
        ccol.addWidget(self.county_source)
        self.county_box.hide()
        self._county_state: Optional[str] = None
        self._filling = False
        self.summary = label("", wrap=True, name="withinSummary", small=True)
        fb.extra.addWidget(self.summary)
        self.within_notes = label("", wrap=True, small=True, muted=True, name="withinNotes")
        self.within_notes.hide()
        fb.extra.addWidget(self.within_notes)

    def _build_variables_extra(self) -> None:
        fb = self.fields["variables"]
        self.attributes_check = QCheckBox("Include margins of error and annotations")
        self.attributes_check.setObjectName("optAttributes")
        self.attributes_check.toggled.connect(lambda on: self._option(attributes=on))
        fb.extra.addWidget(self.attributes_check)

    def _build_foot(self, outer: Any) -> None:
        foot = QFrame()
        foot.setObjectName("queryFoot")
        col = box("v", spacing="gap", parent=foot)
        col.setContentsMargins(METRICS["field_pad"], METRICS["gap"], METRICS["field_pad"], METRICS["gap"])
        self.why = label("", wrap=True, muted=True, small=True, name="planWhy")
        col.addWidget(self.why)
        self.check_line = label("", wrap=True, small=True, muted=True, name="checkLine")
        col.addWidget(self.check_line)
        self.plan_button = button("▸ Request plan", name="planButton", role="disclosure")
        self.plan_button.setCheckable(True)
        self.plan_button.setAccessibleName("Request plan: preview the requests a run would send (optional)")
        self.plan_button.setToolTip(plain_tip("Show the requests before running (optional)"))
        self.plan_button.toggled.connect(self._toggle_plan)
        col.addWidget(self.plan_button)
        self.plan_detail = label("", wrap=True, small=True, selectable=True, name="planDetail")
        # The plan's text scrolls inside its own area, at most
        # METRICS["plan_max"] high, so that a long plan never squeezes the
        # fields (they keep METRICS["query_fields_min"]).
        self.plan_scroll = QScrollArea()
        self.plan_scroll.setObjectName("planScroll")
        self.plan_scroll.setAccessibleName("Request plan details")
        self.plan_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.plan_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.plan_scroll.setWidgetResizable(True)
        self.plan_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.plan_scroll.setWidget(self.plan_detail)
        # The foot's own background shows through (setWidget turns the
        # text's filling on: turned off after it).
        self.plan_scroll.viewport().setAutoFillBackground(False)
        self.plan_detail.setAutoFillBackground(False)
        self.plan_scroll.hide()
        col.addWidget(self.plan_scroll)
        self.plan_key = button("Enter a key…", name="planKey")
        self.plan_key.clicked.connect(lambda: self._ask_key(self.tab) if self._ask_key else None)
        self.plan_key.hide()
        col.addWidget(self.plan_key)
        actions = box("h", spacing="gap")
        self.run_button = button("Run", name="runButton", role="primary")
        self.cancel_button = button("Cancel", name="cancelButton", role="danger")
        self.retry_button = button("Retry what failed", name="retryButton")
        self.run_button.clicked.connect(lambda: self._run(self.tab) if self._run else None)
        self.cancel_button.clicked.connect(self._cancel)
        self.retry_button.clicked.connect(lambda: self.ctx.tabs.retry(self.tab))
        for b in (self.run_button, self.cancel_button, self.retry_button):
            actions.addWidget(b, 1 if b is not self.retry_button else 0)
        col.addLayout(actions)
        outer.addWidget(foot)
        self.foot = foot

    # ------------------------------------------------------------------ editing

    @property
    def model(self) -> Any:
        return self.tab.pane

    def _edit(self, draft: Draft) -> None:
        if self.tab.closed:
            return
        self.ctx.tabs.edit_draft(self.tab, draft)

    def _option(self, **changes: bool) -> None:
        draft = self.model.draft
        if all(getattr(draft.options, k) == v for k, v in changes.items()):
            return
        self._edit(draft.with_options(**changes))

    def _undo(self) -> None:
        self.model.undo_change()
        self.ctx.tabs.draft_changed(self.tab)

    def _dismiss_undo(self) -> None:
        self.model.undo = None
        self.refresh()

    def _cancel(self) -> None:
        self.ctx.tabs.cancel(self.tab)

    # -- what a field's owner is asked (fields.FieldBox) -------------------------------------

    def key(self, field: str, key: Any, text: str) -> bool:
        fb = self.fields[field]
        if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            if fb.open:
                fb.move(1 if key == Qt.Key.Key_Down else -1)
                return True
            if key == Qt.Key.Key_Down and text.strip():
                self.typed(field, text)
                return True
            return False
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            current = fb.current() if fb.open else None
            if current is not None:
                self.take(field, current)
                return True
            return bool(text.strip())
        if key == Qt.Key.Key_Escape:
            if fb.open:
                fb.close_list()
                return True
            if text:
                fb.input.clear()
                return True
            return False
        if key == Qt.Key.Key_Backspace and not text:
            self._remove_last(field)
            return True
        return False

    def _failed_keys(self, field: str) -> list:
        """The reads this field needs whose last read failed."""
        reads = self.ctx.tabs.reads
        keys: list = []
        if field == "product":
            keys = [("products",)]
        elif field == "levels":
            keys = [self._levels_key()] + [k for k in self.model.compiled.waiting if k[0] == "levels"]
        elif field == "variables":
            keys = [self._index_key()] + [k for k in self.model.compiled.waiting if k[0] == "variables"]
        return [k for k in dict.fromkeys(keys) if k is not None and k in reads.failed]

    def _failure_text(self, field: str) -> str:
        keys = self._failed_keys(field)
        if not keys:
            return ""
        what = {"products": "The list of products", "levels": "The geography levels",
                "variables": "The tables and variables"}[keys[0][0]]
        where = f" of {keys[0][1]} {keys[0][2]}" if len(keys[0]) == 3 else ""
        return f"{what}{where} could not be read: {self.ctx.tabs.reads.failed[keys[0]]}"

    def retry(self, field: str) -> None:
        """"Try again": read what the field needs again."""
        keys = self._failed_keys(field)
        self.ctx.tabs.reads.retry(keys)
        self._want(retry=True)
        self.model.recompile(edited=True)
        self.refresh()

    def typed(self, field: str, text: str) -> None:
        """A keystroke in a field: its suggestions, matched here for the
        small lists and on a job for a product's variables."""
        if not text.strip():
            self.fields[field].close_list()
            self._cancel_search()
            return
        self._suggest(field, text)

    def _suggest(self, field: str, text: str) -> None:
        fb = self.fields[field]
        model = self.model
        draft = model.draft
        reads = self.ctx.tabs.reads
        self._want(retry=True)
        if field == "product":
            fams = reads.get(("products",))
            if fams is None:
                fb.set_suggestions([], self._reading(("products",), "the list of products"))
                return
            fb.set_suggestions(suggest_products(text, fams, draft.dataset), f"No product family matches “{text}”.")
        elif field == "vintages":
            fam = self._family()
            available = fam.vintages if fam is not None else ()
            fb.set_suggestions(suggest_vintages(text, available, draft.vintages, draft.dataset),
                               "Type a year such as 2023, or a range such as 2019-2023.")
        elif field == "levels":
            key = self._levels_key()
            levels = reads.get(key) if key else None
            if key is None:
                fb.set_suggestions([], "Choose a product first: its levels are suggested here.")
                return
            if levels is None:
                fb.set_suggestions([], self._reading(key, f"the levels of {key[1]} {key[2]}"))
                return
            fb.set_suggestions(suggest_levels(text, levels, draft.levels), f"No geography level matches “{text}”.")
        elif field == "within":
            fb.set_suggestions(suggest_within(text, draft.scope), f"No state or county matches “{text}”.")
        elif field == "variables":
            key = self._index_key()
            index = reads.get(key) if key else None
            if key is None:
                fb.set_suggestions([], "Choose a product and a vintage first: their tables and variables are "
                                       "suggested here.")
                return
            if index is None:
                fb.set_suggestions([], self._reading(key, f"the variables of {key[1]} {key[2]}"))
                return
            self._search(index, text)

    def _reading(self, key: tuple, what: str) -> str:
        failed = self.ctx.tabs.reads.failed.get(key)
        if failed:
            return f"{what[0].upper()}{what[1:]} could not be read ({failed}). Type again to retry."
        return f"Reading {what}…"

    def _cancel_search(self) -> None:
        if self._search_job is not None:
            self._search_job.cancel()
            self._search_job = None

    def _search(self, index: Any, text: str) -> None:
        self._cancel_search()
        self._search_op += 1
        op = self._search_op
        started = time.perf_counter()
        draft = self.model.draft
        chosen, tables = draft.variables, draft.tables

        def work(token: Any) -> Any:
            return search_variables(index, text, cancel=token, chosen=chosen, chosen_tables=tables)

        def done(outcome: Outcome) -> None:
            fb = self.fields["variables"]
            if op != self._search_op or fb.input.text() != text or outcome.cancelled:
                return  # an older keystroke: the newest wins
            self._search_job = None
            if outcome.error is not None:
                fb.set_suggestions([], "The variables could not be searched.")
                return
            found = outcome.value
            rows = list(found.tables) + list(found.variables)
            fb.set_suggestions(rows, f"No table or variable matches “{text}”.",
                               f"and {'more than ' if found.at_least else ''}{found.more:,} more: type more of a name or of a label"
                               if found.more else "")
            self.latencies.append(time.perf_counter() - started)

        self._search_job = self.ctx.jobs.submit("suggest variables", work, done, owner=self.tab.owner)

    def take(self, field: str, suggestion: Any) -> None:
        """Take a suggestion: the draft is edited, the input cleared and the
        list closed; the focus stays in the input."""
        fb = self.fields[field]
        value = suggestion.value
        draft = self.model.draft
        fb.input.clear()
        fb.close_list()
        if field == "product":
            fam = next((f for f in (self.ctx.tabs.reads.get(("products",)) or ()) if f.dataset == value), None)
            vintages = fam.vintages if fam is not None else ()
            outcome = self.model.choose_product(value, vintages)
            if outcome in ("reading", "ask", ""):
                self.ctx.tabs.draft_changed(self.tab, write=False)
        elif field == "vintages":
            self._edit(draft.add_vintages(value))
        elif field == "levels":
            self._edit(draft.add_level(value))
        elif field == "within":
            if value[0] == "us":
                self._edit(draft.set_nation())
            elif value[0] == "state":
                self._edit(draft.add_state(value[1]))
            else:
                self._edit(draft.add_county(value[1], value[2]))
        elif field == "variables":
            kind, name = value
            if kind == "table":
                self._edit(draft.remove_table(name) if name in draft.tables else draft.add_table(name))
            else:
                self._edit(draft.remove_variable(name) if name in draft.variables else draft.add_variable(name))
        fb.input.setFocus()

    def remove(self, field: str, spec: ChipSpec) -> None:
        draft = self.model.draft
        kind, *rest = spec.key
        if kind == "product":
            self._remove_product()
        elif kind == "vintage":
            self._edit(draft.remove_vintage(rest[0]))
        elif kind == "level":
            self._edit(draft.remove_level(rest[0]))
        elif kind == "nation":
            self._edit(draft.clear_scope())
        elif kind == "state":
            if self.open_state == rest[0]:
                self.open_state = None
            self._edit(draft.remove_state(rest[0]))
        elif kind == "table":
            self._edit(draft.remove_table(rest[0]))
        elif kind == "variable":
            self._edit(draft.remove_variable(rest[0]))
        self.fields[field].input.setFocus()

    def press(self, field: str, spec: ChipSpec) -> None:
        kind, *rest = spec.key
        if kind == "toggle":
            self._edit(self.model.draft.toggle_vintage(rest[0]))
        elif kind == "state":
            self.open_state = None if self.open_state == rest[0] else rest[0]
            self.refresh()

    def _remove_product(self) -> None:
        draft = self.model.draft
        if draft.dataset is None:
            return
        cleared = Draft(levels=draft.levels, scope=draft.scope, options=draft.options)
        text = f"Product {draft.dataset} removed, with its vintages, tables and variables."
        self.ctx.tabs.edit_draft(self.tab, cleared, undo_text=text if (draft.tables or draft.variables) else None)

    def _remove_last(self, field: str) -> None:
        draft = self.model.draft
        if field == "product":
            self._remove_product()
        elif field == "vintages" and draft.vintages:
            self._edit(draft.remove_vintage(draft.vintages[-1]))
        elif field == "levels" and draft.levels:
            self._edit(draft.remove_level(draft.levels[-1].key))
        elif field == "within":
            if draft.scope.kind == STATES:
                self._edit(draft.remove_state(draft.scope.states[-1].state))
            elif draft.scope.kind in (NATION, OTHER):
                self._edit(draft.clear_scope())
        elif field == "variables":
            if draft.variables:
                self._edit(draft.remove_variable(draft.variables[-1]))
            elif draft.tables:
                self._edit(draft.remove_table(draft.tables[-1]))

    def _toggle_all_states(self) -> None:
        self.all_states = not self.all_states
        self.refresh()

    def _every_county(self, on: bool) -> None:
        state = self._county_state
        if self._filling or state is None:
            return
        self._edit(self.model.draft.set_counties(state, None if on else ()))

    def _county_ticked(self, item: QListWidgetItem) -> None:
        state = self._county_state
        if self._filling or state is None:
            return
        ticked = []
        for row in range(self.county_list.count()):
            it = self.county_list.item(row)
            if it.checkState() == Qt.CheckState.Checked:
                ticked.append(it.data(Qt.ItemDataRole.UserRole))
        every = len(ticked) == self.county_list.count()
        self._edit(self.model.draft.set_counties(state, None if every else tuple(ticked)))

    def _toggle_plan(self, on: bool) -> None:
        if on:
            self.model.open_preview()
        else:
            self.model.close_preview()
        self.refresh()

    # ------------------------------------------------------------------ reads

    def _family(self) -> Any:
        dataset = self.model.draft.dataset
        fams = self.ctx.tabs.reads.get(("products",))
        if dataset is None or fams is None:
            return None
        return next((f for f in fams if f.dataset == dataset), None)

    def _newest(self) -> Optional[int]:
        draft = self.model.draft
        if draft.vintages:
            return draft.vintages[-1]
        fam = self._family()
        return fam.vintages[-1] if fam is not None and fam.vintages else None

    def _levels_key(self) -> Optional[tuple]:
        draft = self.model.draft
        newest = self._newest()
        return ("levels", draft.dataset, newest) if draft.dataset and newest else None

    def _index_key(self) -> Optional[tuple]:
        draft = self.model.draft
        newest = self._newest()
        return ("variables", draft.dataset, newest) if draft.dataset and newest else None

    def _want(self, retry: bool = False) -> None:
        """Tell the reads what the pane wants now (what it suggests from)."""
        if self.tab.closed:
            return
        keys = {("products",)}
        for key in (self._levels_key(), self._index_key()):
            if key is not None:
                keys.add(key)
        tabs = self.ctx.tabs
        tabs.reads.want((self.tab.id, "pane"), keys, lambda _key: self._arrived(), retry=retry)

    def _arrived(self) -> None:
        if self.tab.closed:
            return
        self.ctx.tabs.draft_changed(self.tab, write=False)

    # ------------------------------------------------------------------ refresh

    def refresh(self, update: Any = None) -> None:
        """Show what the tab's draft holds now. Cheap when nothing changed;
        never touches an input's text or caret, never replaces a chip under
        a pressed pointer."""
        if self.tab.closed:
            return
        self.refreshes += 1
        started = time.perf_counter()
        for fb in self.fields.values():
            fb.turn_started = started  # one budget for new chips in this refresh
        model = self.model
        self._want()
        fixed = model.fixed is not None
        if self.fixed.isVisibleTo(self) != fixed or not self._shown_once:
            self._shown_once = True
            for fb in self.fields.values():
                fb.setVisible(not fixed)
            self.options.setVisible(not fixed)
            self.fixed.setVisible(fixed)
        if fixed:
            for k, text in describe_query(model.fixed).items():
                if self.fixed_lines[k].text() != text:
                    self.fixed_lines[k].setText(text)
            self.kept.hide()
        else:
            self._refresh_fields()
        self._refresh_notices()
        self._refresh_foot()
        self._refresh_dialog()
        self._order()
        # The suggestions of a field being typed in follow what arrived.
        for field, fb in self.fields.items():
            if fb.input.hasFocus() and fb.input.text().strip() and fb.list.isVisible() and not fb.suggestions \
                    and field != "variables":
                self._suggest(field, fb.input.text())
            elif field == "variables" and fb.input.text().strip() and fb.list.isVisible() and not fb.suggestions \
                    and self._search_job is None and self._index_key() and self.ctx.tabs.reads.get(self._index_key()):
                self._suggest(field, fb.input.text())

    def _refresh_fields(self) -> None:
        model = self.model
        draft = model.draft
        compiled = model.compiled
        issues = issues_by_field(model.issues())
        reads = self.ctx.tabs.reads
        fam = self._family()

        for name in ("product", "levels", "variables"):
            self.fields[name].set_failure(self._failure_text(name))

        # Product
        fb = self.fields["product"]
        specs = []
        if draft.dataset:
            title = fam.title if fam is not None else ""
            specs.append(ChipSpec(("product",), draft.dataset, title, remove=f"Remove the product {draft.dataset}"))
        fb.set_chips(specs)
        fb.input.setPlaceholderText("Change: type a path or words" if draft.dataset else TITLES["product"][1])
        fb.set_state(bool(draft.dataset), "", self._need(compiled, "product"), issues.get("product", ()),
                     self._urgent("product"))

        # Vintages
        fb = self.fields["vintages"]
        available = fam.vintages if fam is not None else ()
        shown = available[-SHOWN_VINTAGES:]
        specs = [ChipSpec(("toggle", v), "", str(v), kind="toggle", checked=v in draft.vintages,
                          action=f"{'Remove' if v in draft.vintages else 'Add'} {v}") for v in shown]
        specs += [ChipSpec(("vintage", v), "", str(v), remove=f"Remove {v}") for v in draft.vintages if v not in shown]
        fb.set_chips(specs)
        earlier = len(available) - len(shown)
        more = f"and {earlier} earlier: type them" if earlier > 0 else ""
        if self.vintage_more.text() != more:
            self.vintage_more.setText(more)
        self.vintage_more.setVisible(bool(more))
        fb.set_state(bool(draft.vintages), "one combined table" if len(draft.vintages) > 1 else "",
                     self._need(compiled, "vintages"), issues.get("vintages", ()), self._urgent("vintages"))

        # Geography levels
        fb = self.fields["levels"]
        names = [lv.name for lv in draft.levels]
        specs = []
        for lv in draft.levels:
            text = lv.name + (f" · in {' › '.join(lv.requires)}" if names.count(lv.name) > 1 and lv.requires else "")
            specs.append(ChipSpec(("level", lv.key), lv.sumlev or "", text, remove=f"Remove {lv.name}",
                                  tip=f"{lv.name}, within {' › '.join(lv.requires) or 'the nation'}"))
        fb.set_chips(specs)
        notes = compiled.notes_at("levels")
        fb.set_state(bool(draft.levels), "one table, by level" if len(draft.levels) > 1 else "",
                     self._need(compiled, "levels") or "\n".join(notes), issues.get("levels", ()),
                     self._urgent("levels"))

        # Within
        self._refresh_within(issues)

        # Variables
        fb = self.fields["variables"]
        index = reads.get(self._index_key()) if self._index_key() else None
        kept = {k.name: k for k in compiled.kept}
        specs = []
        for t in draft.tables:
            title = index.table_title.get(t, "") if index is not None else ""
            where = f" · {kept[t].present[0]}–{kept[t].present[-1]} only" if t in kept else ""
            specs.append(ChipSpec(("table", t), t, shorten(title or "table", 34) + where, remove=f"Remove {t} from the query",
                                  tip=title))
        for n in draft.variables:
            lab = index.label(n) if index is not None else ""
            lab = lab if says_more(n, lab) else ""  # a label that only repeats the identifier is not shown
            where = years_only(kept[n].present) if n in kept else ""
            text = " · ".join(x for x in (shorten(lab, 30) if lab else "", where) if x)
            specs.append(ChipSpec(("variable", n), n, text, kind="variable",
                                  remove=f"Remove {n} from the query", tip=lab or n))
        fb.set_chips(specs)
        n = len(draft.tables) + len(draft.variables)
        fb.set_state(bool(n), f"{n} chosen" if n else "", self._need(compiled, "variables"), issues.get("variables", ()),
                     self._urgent("variables"))
        self._set_check(self.attributes_check, draft.options.attributes)
        self._set_check(self.names_check, draft.options.names)
        self._set_check(self.geoids_check, draft.options.geoids)
        text = "\n".join(issues.get("options", ()))
        if self.options_issue.text() != text:
            self.options_issue.setText(text)
        self.options_issue.setVisible(bool(text))
        self._refresh_kept(compiled)

    def _refresh_within(self, issues: dict) -> None:
        model = self.model
        draft = model.draft
        compiled = model.compiled
        fb = self.fields["within"]
        scope = draft.scope
        specs = []
        fine = not draft.levels or any("county" in lv.hierarchy for lv in draft.levels)
        if scope.kind == NATION:
            specs.append(ChipSpec(("nation",), "us", "United States", remove="Remove the whole nation"))
        elif scope.kind == STATES:
            states = scope.states
            folded = len(states) > FOLD_STATES and not self.all_states
            for s in (states[:FOLDED_STATES] if folded else states):
                name = places.state_label(s.state)
                if s.counties is None:
                    meta = (f"all {places.county_count(s.state)} counties" if places.county_count(s.state)
                            else "every county") if fine else "the state"
                elif len(s.counties) == 1:
                    meta = places.county_label(s.state, s.counties[0])
                else:
                    meta = f"{len(s.counties)} counties"
                can_open = fine and bool(places.counties_of(s.state))
                specs.append(ChipSpec(("state", s.state), s.state, shorten(f"{name} · {meta}", 34), remove=f"Remove {name}",
                                      action=(f"Choose the counties of {name}" if can_open else "")))
            more = (f"and {len(states) - FOLDED_STATES} more" if folded else
                    ("fewer" if len(states) > FOLD_STATES else ""))
            self.states_more.setText(more)
            self.states_more.setVisible(bool(more))
        if scope.kind != STATES:
            self.states_more.hide()
        fb.set_chips(specs)
        other = scope.kind == OTHER
        text = "\n".join(c.describe() for c in scope.clauses[:20]) + (
            f"\n…and {len(scope.clauses) - 20} more" if len(scope.clauses) > 20 else "") if other else ""
        if self.other_text.text() != text:
            self.other_text.setText(text)
        self.other_text.setVisible(other)
        self.other_replace.setVisible(other)
        # The open state's counties.
        open_state = self.open_state if scope.kind == STATES and scope.state(self.open_state or "") else None
        self._fill_counties(open_state)
        summary = within_summary(draft)
        if self.summary.text() != summary:
            self.summary.setText(summary)
        notes = "\n".join(compiled.notes_at("within"))
        if self.within_notes.text() != notes:
            self.within_notes.setText(notes)
        self.within_notes.setVisible(bool(notes))
        remark = f"{len(scope.states)} states" if scope.kind == STATES and len(scope.states) > 1 else ""
        fb.set_state(scope.kind != "unset", remark, self._need(compiled, "within"), issues.get("within", ()),
                     self._urgent("within"))

    def _fill_counties(self, state: Optional[str]) -> None:
        fb = self.fields["within"]
        if state is None:
            self._county_state = None
            fb.attach(None, self.county_box)
            return
        entry = self.model.draft.scope.state(state)
        chosen = entry.counties
        key = (state, chosen)
        if getattr(self, "_county_key", None) == key and self.county_box.isVisible():
            return
        self._county_key = key
        self._filling = True
        try:
            self.every_county.setText(f"Every county of {places.state_label(state)} "
                                      f"({places.county_count(state) or 0})")
            self.every_county.setChecked(chosen is None)
            if self._county_state != state:
                self.county_list.clear()
                for c in places.counties_of(state):
                    item = QListWidgetItem(f"{places.county_label(state, c)}  {c}")
                    item.setData(Qt.ItemDataRole.UserRole, c)
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                    self.county_list.addItem(item)
                rows = max(1, self.county_list.count())
                row = self.county_list.sizeHintForRow(0) if self.county_list.count() else METRICS["row_height"]
                frame = 2 * self.county_list.frameWidth()
                self.county_list.setFixedHeight(min(METRICS["county_list"], rows * max(row, 1) + frame))
            for row in range(self.county_list.count()):
                item = self.county_list.item(row)
                on = chosen is None or item.data(Qt.ItemDataRole.UserRole) in chosen
                item.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
            self._county_state = state
        finally:
            self._filling = False
        fb.attach(("state", state), self.county_box)

    def _refresh_kept(self, compiled: Any) -> None:
        texts = tuple((kept_text(k), k.missing) for k in compiled.kept)
        if texts == self._kept_texts:
            return
        self._kept_texts = texts
        while self.kept_rows.count():
            item = self.kept_rows.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        self.drop_buttons = []
        for text, missing in texts:
            line = QWidget()
            row = box("h", spacing="gap", parent=line)
            row.addWidget(label(text + ".", wrap=True, name="keptText"), 1)
            for year in missing:
                b = button(f"Drop {year}", name=f"drop-{year}", role="link",
                           tip=f"Remove {year} from the query instead")
                b.clicked.connect(lambda _=False, y=year: self._edit(self.model.draft.remove_vintage(y)))
                row.addWidget(b)
                self.drop_buttons.append(b)
            self.kept_rows.addWidget(line)
        self.kept.setVisible(bool(texts))

    def _refresh_notices(self) -> None:
        model = self.model
        undo = model.undo
        text = undo[1] if undo is not None else ""
        if self.undo_text.text() != text:
            self.undo_text.setText(text)
        self.undo.setVisible(undo is not None)
        if model.fixed is not None:
            self.notice.say(f"This query is shown as it was written: {model.fixed_reason} It runs as it is.", "info")
        else:
            self.notice.say(model.notice, "warn")

    def _refresh_foot(self) -> None:
        tab = self.tab
        model = self.model
        compiled = model.compiled
        running = tab.running
        why = ""
        if model.fixed is None and model.query is None:
            why = needed(compiled) or ""
            if compiled.waiting and not compiled.reasons:
                failed = [self.ctx.tabs.reads.failed.get(k) for k in compiled.waiting]
                failed = [f for f in failed if f]
                if failed:
                    why = f"The product's metadata could not be read ({failed[0]}). Edit the query to try again."
        elif model.issues():
            first = issues_by_field(model.issues())
            field, texts = next(iter(first.items()))
            why = f"Not yet runnable: {texts[0]}"
        self._say(self.why, why)
        check = model.check
        line = ""
        if model.checking:
            line = "Checking… Run waits for the check of the query against the product's metadata."
        elif check.status == RUNNING:
            line = "Checking the query against the product's metadata…"
        elif check.status == FAILED:
            line = f"The query could not be checked against the metadata ({check.reason}); the run checks it again."
        self._say(self.check_line, line)
        # The request plan.
        open_ = model.preview_open
        if self.plan_button.isChecked() != open_:
            self.plan_button.blockSignals(True)
            self.plan_button.setChecked(open_)
            self.plan_button.blockSignals(False)
        self.plan_button.setText(("▾ " if open_ else "▸ ") + "Request plan")
        plan = self._plan_text() if open_ else ""
        self._say(self.plan_detail, plan)
        if self.plan_scroll.isVisibleTo(self) != bool(plan):
            self.plan_scroll.setVisible(bool(plan))
        self._fit_plan()
        self.plan_key.setVisible(open_ and model.preview.status in (NO_KEY, KEY_REFUSED))
        # Run, Cancel, Retry.
        self.run_button.setVisible(not running)
        self.run_button.setText("Run again" if tab.stale and tab.has_result else "Run")
        self.run_button.setEnabled(model.can_run and not running)
        self.run_button.setToolTip(plain_tip(why or "Run the query. Preview is not required."))
        self.cancel_button.setVisible(running)
        cancelling = running and tab.controller.cancelling
        self.cancel_button.setEnabled(running and not cancelling)
        self.cancel_button.setText("Cancelling…" if cancelling else "Cancel")
        self.retry_button.setVisible(tab.can_retry)

    def _fit_plan(self) -> None:
        """The plan's area as high as its text, up to METRICS["plan_max"]."""
        if not self.plan_scroll.isVisibleTo(self):
            return
        # The foot's column is the pane's width less its margins (known
        # before the area itself is laid out).
        width = self.foot.width() - 2 * METRICS["field_pad"]
        need = self.plan_detail.heightForWidth(width) if width > 0 else METRICS["plan_max"]
        if need > METRICS["plan_max"]:  # it scrolls: the scroll bar takes some of the width
            need = self.plan_detail.heightForWidth(width - self.plan_scroll.verticalScrollBar().sizeHint().width())
        height = max(1, min(METRICS["plan_max"], need))
        if self.plan_scroll.height() != height or self.plan_scroll.minimumHeight() != height:
            self.plan_scroll.setFixedHeight(height)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt's name
        super().resizeEvent(event)
        self._fit_plan()

    def _plan_text(self) -> str:
        preview = self.model.preview
        if self.model.query is None:
            return "The plan is shown once the query is complete: " + (needed(self.model.compiled) or "") + "."
        if preview.status == RUNNING:
            return "Planning… (this sends the lookups that list places)"
        if preview.status == NO_KEY:
            return PLAN_NO_KEY
        if preview.status == KEY_REFUSED:
            return PLAN_KEY_REFUSED
        if preview.status == FAILED:
            return f"The plan could not be made: {preview.reason}"
        if preview.status != READY or preview.summary is None:
            return ""
        lines = plan_lines(preview.summary, preview.warnings)
        return "\n".join(lines)

    def _refresh_dialog(self) -> None:
        asking = self.model.asking
        if asking is None:
            if self.dialog is not None:
                self.dialog.dismiss()
                self.dialog = None
            return
        if self.dialog is not None and self.dialog.change is asking[1]:
            return
        if self.dialog is not None:
            self.dialog.dismiss()

        def answer(accept: bool) -> None:
            self.dialog = None
            if not self.tab.closed:
                self.model.answer_change(accept)

        self.dialog = ChangeDialog(asking[1], answer, self.window())
        self.dialog.open()

    # ------------------------------------------------------------------ the focus order

    def focus_chain(self) -> list:
        """The pane's controls in the order Tab reaches them: the Undo
        notice; each field's chips (an open state's counties under its
        chip), its "Try again", its input and its own controls, from Product
        to Variables; the names kept where available; the options; the
        request plan; Run, Cancel, Retry."""
        chain: list = [self.undo_button, self.undo_dismiss]
        for name, fb in self.fields.items():
            for w in fb.widgets:
                for part in (getattr(w, "button", None), getattr(w, "remove", None)):
                    if part is not None:
                        chain.append(part)
                if not hasattr(w, "remove"):
                    chain.append(w)
                if fb.attached is not None and fb.attached[0] == w.spec.key:
                    chain += [self.every_county, self.county_list]
            chain.append(fb.retry)
            chain.append(fb.input)
            if name == "within":
                chain += [self.states_more, self.other_replace]
            if name == "variables":
                chain.append(self.attributes_check)
        chain += list(self.drop_buttons)
        chain += [self.names_check, self.geoids_check, self.fixed_new, self.plan_button, self.plan_key,
                  self.run_button, self.cancel_button, self.retry_button]
        return chain

    def chips_made(self, field: str) -> None:
        """A field made chips in a later turn of the event loop: the focus
        order takes them in."""
        if not self.tab.closed:
            self._order()

    def _order(self) -> None:
        chain = self.focus_chain()
        signature = tuple(id(w) for w in chain)
        if signature == getattr(self, "_chain", None):
            return
        self._chain = signature
        for a, b in zip(chain, chain[1:]):
            QWidget.setTabOrder(a, b)

    # ------------------------------------------------------------------ helpers

    def _urgent(self, field: str) -> bool:
        """A missing choice blocks something already asked for: a Run or a
        preview was asked for, or (for Within) a level chosen needs a state."""
        model = self.model
        if model.asked:
            return True
        return field == "within" and any("state" in lv.hierarchy for lv in model.draft.levels)

    def _need(self, compiled: Any, field: str) -> str:
        if self.model.fixed is not None or compiled.ok:
            return ""
        texts = compiled.reasons_at(field)
        return texts[0] if texts else ""

    @staticmethod
    def _say(widget: Any, text: str) -> None:
        if widget.text() != text:
            widget.setText(text)
        if widget.isVisibleTo(widget.parentWidget()) != bool(text):
            widget.setVisible(bool(text))

    @staticmethod
    def _set_check(box_: QCheckBox, on: bool) -> None:
        if box_.isChecked() != on:
            box_.blockSignals(True)
            box_.setChecked(on)
            box_.blockSignals(False)

    def focus_first(self) -> None:
        """The focus in the first field (a new query)."""
        self.fields["product"].input.setFocus()

    def dispose(self) -> None:
        self._cancel_search()
        if self.dialog is not None:
            self.dialog.dismiss()
            self.dialog = None


def shorten(text: str, limit: int = 60) -> str:
    text = text.replace("!!", " › ").replace(":", "")
    if text.startswith("Estimate › "):
        text = text[len("Estimate › "):]
    return text if len(text) <= limit else text[: limit - 1] + "…"


def says_more(name: str, label: str) -> bool:
    """Whether a variable's label says more than its identifier: not empty,
    and not the identifier again (alone, or after the service's
    "Estimate" heading)."""
    text = shorten(label, 10_000).strip(" ›").lower()
    if text.startswith("estimate"):
        text = text[len("estimate"):].strip(" ›")
    return bool(text) and text != name.lower()


def years_only(years: tuple) -> str:
    return f"{years[0]} only" if len(years) == 1 else f"{years[0]}–{years[-1]} only"
