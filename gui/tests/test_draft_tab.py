"""One tab's draft with its host: catalog reads, the engine's check with
its identity, kept where available, the preview, and a change of product.

Plain: a real job runner drained by the test, an engine double whose calls
wait at gates the test opens, never a sleep."""

import threading
import time
from types import SimpleNamespace

import pytest

from cendat.contracts import (
    GroupRecord,
    Issue,
    LevelRecord,
    LevelRef,
    MetadataUnavailableError,
    ProductRecord,
    ProductRef,
    RunSettings,
    VariableRecord,
)
from cendat.contracts.errors import SELECTION_UNKNOWN_VARIABLE

from cendat_gui.controller import TabController
from cendat_gui.draft.model import Draft, LevelChoice
from cendat_gui.draft.reads import Reads
from cendat_gui.draft.tabdraft import CLEAN, FAILED, ISSUES, NO_KEY, READY, RUNNING, TabDraft
from cendat_gui.jobs import JobRunner, Owner

BOUND = 15.0
STATE = LevelRef(name="state", sumlev="040", requires=())
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
VINTAGES = tuple(range(2012, 2024))


class Catalog:
    """A catalog of two families: acs/acs5 (B19013_001E from 2013 only) and
    test/other (no B19013 at all, no county level)."""

    def __init__(self):
        self.generation = 1
        self.calls = []
        self.gate = threading.Event()
        self.gate.set()
        self.fail = set()
        self.lock = threading.Lock()

    def _note(self, what):
        with self.lock:
            self.calls.append(what)
        assert self.gate.wait(BOUND)
        if what[0] in self.fail:
            raise MetadataUnavailableError(Issue(code="metadata.unavailable", message="The metadata could not be read."))

    def products(self, *, cancel=None):
        self._note(("products",))
        out = [ProductRecord.make(ref=ProductRef(dataset="acs/acs5", vintage=v), title=f"ACS 5-year {v}") for v in VINTAGES]
        out += [ProductRecord.make(ref=ProductRef(dataset="test/other", vintage=v), title="Other") for v in (2022, 2023)]
        return tuple(out)

    def levels(self, product, *, cancel=None):
        self._note(("levels", product.dataset, product.vintage))
        refs = (STATE, COUNTY) if product.dataset == "acs/acs5" else (STATE,)
        return tuple(LevelRecord(product=product, level=r) for r in refs)

    def variables(self, product, *, cancel=None):
        self._note(("variables", product.dataset, product.vintage))
        names = ["B01001_001E"]
        if product.dataset == "acs/acs5" and product.vintage >= 2013:
            names.append("B19013_001E")
        return tuple(VariableRecord(product=product, name=n, label=f"Estimate!!{n}", groups=(n[:6],)) for n in names)

    def groups(self, product, *, cancel=None):
        return (GroupRecord(product=product, name="B01001", description="Sex by age"),)


class Engine:
    """``check`` answers what ``answers`` says for a query's names, at a
    gate per call; ``plan`` returns a plan-like value."""

    def __init__(self):
        self.catalog = Catalog()
        self.checks = []  # (query, gate, entered)
        self.lock = threading.Lock()
        self.hold = False

    def check(self, query, *, cancel=None):
        gate, entered = threading.Event(), threading.Event()
        with self.lock:
            self.checks.append((query, gate, entered))
            hold = self.hold
        entered.set()
        if hold:
            assert gate.wait(BOUND)
        issues = []
        for t, target in enumerate(query.targets):
            for j, name in enumerate(getattr(target.measures, "names", ())):
                if name == "B19013_001E" and target.product.vintage < 2013 or name == "B99999_001E":
                    issues.append(Issue(code=SELECTION_UNKNOWN_VARIABLE, message="No variable of this name.",
                                        field="variables", path=("targets", t, "measures", "names", j),
                                        product=target.product, value=name))
        return tuple(issues)

    def plan(self, query, *, settings=None, cancel=None):
        summary = SimpleNamespace(requests_exact=len(query.targets), requests_estimated=0)
        return SimpleNamespace(summary=lambda retries: summary, warnings=())


class Host:
    def __init__(self, engine, jobs):
        self.engine = engine
        self.jobs = jobs
        self.reads = Reads(jobs, lambda: engine.catalog)
        self.run_settings = RunSettings()
        self.key = True
        self.changes = 0

    def has_key(self):
        return self.key

    def draft_changed(self, tab, write=True):
        self.changes += 1

    def set_query(self, tab, query):
        tab.controller.edit(query)


@pytest.fixture
def kit():
    jobs = JobRunner()
    engine = Engine()
    host = Host(engine, jobs)
    tab = SimpleNamespace(id="t1", owner=Owner("tab"), closed=False, controller=TabController(engine, lambda: None))
    tab.pane = TabDraft(tab, host)
    yield SimpleNamespace(jobs=jobs, engine=engine, host=host, tab=tab, pane=tab.pane)
    for _q, gate, _e in engine.checks:
        gate.set()
    engine.catalog.gate.set()
    jobs.close(timeout=5)


def settle(kit, until=lambda: True, *, idle=True):
    """Deliver the jobs' outcomes until ``until()`` holds (and, with
    ``idle``, no job is left: none is held at a gate)."""
    deadline = time.monotonic() + BOUND
    while time.monotonic() < deadline:
        kit.jobs.wait_idle(BOUND if idle else 0.01)
        kit.jobs.drain()
        if until() and (not idle or kit.jobs.idle):
            return
    raise AssertionError("not settled")


ACS = LevelChoice("county", ("state",), "050")


def ready_draft(**kw):
    fields = {"dataset": "acs/acs5", "vintages": (2023,), "levels": (ACS,), "variables": ("B01001_001E",)}
    fields.update(kw)
    return Draft(**fields).set_nation()


def test_an_edit_compiles_once_the_levels_are_read_then_checks(kit):
    kit.pane.edit(ready_draft())
    assert kit.pane.compiled.waiting == (("levels", "acs/acs5", 2023),) and kit.pane.query is None
    settle(kit, lambda: kit.pane.check.status == CLEAN)
    assert kit.pane.query is not None and kit.tab.controller.query == kit.pane.query and kit.pane.can_run


def test_a_late_check_of_an_older_revision_changes_nothing(kit):
    kit.pane.edit(ready_draft())
    settle(kit, lambda: kit.pane.check.status == CLEAN)
    kit.engine.hold = True
    kit.pane.edit(kit.pane.draft.add_variable("B99999_001E"))  # check A: it will find a problem
    assert kit.pane.check.status == RUNNING
    settle(kit, lambda: len(kit.engine.checks) == 2, idle=False)
    first = kit.engine.checks[1]
    kit.pane.edit(kit.pane.draft.remove_variable("B99999_001E"))  # check B, of the newer revision
    settle(kit, lambda: len(kit.engine.checks) == 3, idle=False)
    first[1].set()  # A arrives after B started
    settle(kit, lambda: kit.pane.dropped == 1, idle=False)
    assert kit.pane.check.status == RUNNING and kit.pane.issues() == ()  # A changed nothing
    kit.engine.checks[2][1].set()
    settle(kit, lambda: kit.pane.check.status == CLEAN)
    assert kit.pane.can_run


def test_the_newest_check_wins_and_its_issues_hold_run_back(kit):
    kit.pane.edit(ready_draft(variables=()).add_variable("B99999_001E"))
    settle(kit, lambda: kit.pane.check.status == ISSUES)
    assert not kit.pane.can_run and kit.pane.issues()[0].value == "B99999_001E"


def test_kept_where_available_drops_only_the_vintage_that_lacks_the_name(kit):
    d = Draft(dataset="acs/acs5", vintages=VINTAGES, levels=(ACS,), variables=("B19013_001E",)).set_nation()
    kit.pane.edit(d)
    settle(kit, lambda: kit.pane.check.status == CLEAN)
    query = kit.pane.query
    assert 2012 not in {t.product.vintage for t in query.targets} and len(query.targets) == 11
    (kept,) = kit.pane.compiled.kept
    assert (kept.name, kept.missing) == ("B19013_001E", (2012,))
    assert kit.pane.can_run


def test_a_name_no_chosen_vintage_has_stays_a_problem(kit):
    d = Draft(dataset="acs/acs5", vintages=(2012,), levels=(ACS,), variables=("B19013_001E",)).set_nation()
    kit.pane.edit(d)
    settle(kit, lambda: kit.pane.check.status == ISSUES)
    assert not kit.pane.compiled.kept and not kit.pane.can_run


def test_a_check_that_cannot_read_the_metadata_does_not_hold_run_back(kit):
    def broken(query, *, cancel=None):
        raise MetadataUnavailableError(Issue(code="metadata.unavailable", message="The metadata could not be read."))

    kit.engine.check = broken
    kit.pane.edit(ready_draft())
    settle(kit, lambda: kit.pane.check.status == FAILED)
    assert kit.pane.can_run and "could not be read" in kit.pane.check.reason


def test_a_closed_tab_receives_nothing(kit):
    kit.engine.hold = True
    kit.pane.edit(ready_draft())
    settle(kit, lambda: kit.pane.check.status == RUNNING and kit.engine.checks, idle=False)
    kit.tab.closed = True
    kit.tab.owner.close()
    kit.pane.close()
    changes = kit.host.changes
    for _q, gate, _e in kit.engine.checks:
        gate.set()
    settle(kit)
    assert kit.pane.check.status == RUNNING and kit.host.changes == changes


def test_the_preview_with_a_key_without_one_and_after_an_edit(kit):
    kit.pane.edit(ready_draft())
    settle(kit, lambda: kit.pane.check.status == CLEAN)
    kit.host.key = False
    kit.pane.open_preview()
    assert kit.pane.preview.status == NO_KEY
    kit.host.key = True
    kit.pane.close_preview()
    kit.pane.open_preview()
    settle(kit, lambda: kit.pane.preview.status == READY)
    assert kit.pane.preview.summary.requests_exact == 1
    kit.pane.edit(kit.pane.draft.add_variable("B01001_002E"))
    settle(kit)
    assert kit.pane.preview.status != READY and not kit.pane.preview_open  # an edit closes it


def test_a_failed_read_is_not_remembered_and_is_read_again_on_the_next_need(kit):
    kit.engine.catalog.fail.add("levels")
    kit.pane.edit(ready_draft())
    settle(kit, lambda: ("levels", "acs/acs5", 2023) in kit.host.reads.failed)
    started = kit.host.reads.reads_started
    kit.pane.recompile()  # not an edit: no new read
    settle(kit)
    assert kit.host.reads.reads_started == started
    kit.engine.catalog.fail.clear()
    kit.pane.edit(kit.pane.draft.with_options(names=False))  # an edit: read again
    settle(kit, lambda: kit.pane.check.status == CLEAN)
    assert kit.host.reads.get(("levels", "acs/acs5", 2023)) == (STATE, COUNTY)


def test_a_read_nobody_wants_is_cancelled_and_the_cache_is_bounded(kit):
    reads = kit.host.reads
    kit.engine.catalog.gate.clear()
    reads.want("a", {("levels", "acs/acs5", 2020)})
    handle = reads._inflight[("levels", "acs/acs5", 2020)]
    reads.want("a", set())
    assert handle.cancelled and not reads.pending(("levels", "acs/acs5", 2020))
    kit.engine.catalog.gate.set()
    small = Reads(kit.jobs, lambda: kit.engine.catalog, limit=3)
    small.want("b", {("levels", "acs/acs5", v) for v in VINTAGES})
    settle(kit)
    assert sum(small.get(("levels", "acs/acs5", v)) is not None for v in VINTAGES) == 3


def test_a_new_catalog_generation_drops_what_was_kept(kit):
    reads = kit.host.reads
    reads.want("a", {("levels", "acs/acs5", 2023)})
    settle(kit)
    assert reads.get(("levels", "acs/acs5", 2023)) is not None
    kit.engine.catalog.generation = 2
    reads.want("a", {("levels", "acs/acs5", 2022)})
    settle(kit)
    assert reads.get(("levels", "acs/acs5", 2023)) is None and reads.generation == 2


def test_a_product_change_without_loss_changes_at_once_and_undo_restores_exactly(kit):
    d = Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(LevelChoice("state", (), "040"),),
              variables=("B01001_001E",)).set_nation()
    kit.pane.edit(d)
    settle(kit)
    assert kit.pane.choose_product("test/other", (2022, 2023)) == "reading"
    settle(kit, lambda: kit.pane.draft.dataset == "test/other")
    assert kit.pane.undo is not None and "nothing was lost" in kit.pane.undo[1]
    assert kit.pane.undo_change() and kit.pane.draft == d


def test_a_product_change_that_loses_something_asks_first(kit):
    d = Draft(dataset="acs/acs5", vintages=(2019, 2023), levels=(ACS,), variables=("B01001_001E", "B19013_001E")).set_nation()
    kit.pane.edit(d)
    settle(kit)
    kit.pane.choose_product("test/other", (2022, 2023))
    settle(kit, lambda: kit.pane.asking is not None)
    following, change = kit.pane.asking
    assert change.lost_vintages == (2019,) and change.lost_variables == ("B19013_001E",)
    assert [lv.name for lv in change.lost_levels] == ["county"]
    assert kit.pane.draft == d  # nothing changes until the answer
    kit.pane.answer_change(False)
    assert kit.pane.draft == d and kit.pane.asking is None
    kit.pane.choose_product("test/other", (2022, 2023))
    settle(kit, lambda: kit.pane.asking is not None)
    kit.pane.answer_change(True)
    assert kit.pane.draft.dataset == "test/other" and kit.pane.draft.variables == ("B01001_001E",)
    kit.pane.undo_change()
    assert kit.pane.draft == d


def test_an_empty_draft_takes_a_product_at_once_with_its_newest_vintage(kit):
    assert kit.pane.choose_product("acs/acs5", VINTAGES) == "set"
    assert kit.pane.draft.dataset == "acs/acs5" and kit.pane.draft.vintages == (2023,) and kit.pane.undo is None


def test_both_mode_a_table_a_vintage_lacks_is_kept_where_available_as_a_variable_is(kit):
    from cendat_gui.draft.compile import kept_text

    d = Draft(dataset="acs/acs5", vintages=(2012, 2013), levels=(ACS,), tables=("B19013",),
              variables=("B01001_001E",)).set_nation()
    kit.pane.edit(d)
    settle(kit, lambda: kit.pane.check.status == CLEAN)
    (kept,) = kit.pane.compiled.kept
    assert (kept.kind, kept.name, kept.missing, kept.present) == ("table", "B19013", (2012,), (2013,))
    assert kept_text(kept) == "B19013 is not published for 2012: kept where available (2013 only)"
    names = {t.product.vintage: t.measures.names for t in kit.pane.query.targets}
    assert names == {2012: ("B01001_001E",), 2013: ("B01001_001E", "B19013_001E")}
    # The same notice and the same "Drop 2012" as for a variable: the pane draws both from the same list.
    v = Draft(dataset="acs/acs5", vintages=(2012, 2013), levels=(ACS,), variables=("B19013_001E",)).set_nation()
    kit.pane.edit(v)
    settle(kit, lambda: kit.pane.check.status == CLEAN and kit.pane.compiled.kept)
    (other,) = kit.pane.compiled.kept
    assert (other.missing, other.present) == (kept.missing, kept.present)
