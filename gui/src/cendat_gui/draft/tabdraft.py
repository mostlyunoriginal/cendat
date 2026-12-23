"""One tab's query pane, as data: the draft and what is known about it. No
Qt here.

A :class:`TabDraft` holds the tab's draft and its revision, the outcome of
its compile, the engine's last check, what is kept where available, the
request plan's preview, a change of product waiting for its reads or its
answer, and the Undo of the last such change. Its host (the app's
:class:`~cendat_gui.tabs.Tabs`) gives it the job runner, the engine, the
catalog reads, whether a key is held, and two calls: ``draft_changed(tab)``
(write the session, tell the window) and ``set_query(tab, query)`` (tell
the controller).

**The one way to edit** is :meth:`TabDraft.edit`: the draft is replaced,
its revision moves on, the session is written, the draft compiled with
what has been read, the controller told of the query (only when it is a
different one: a result stays current when an edit comes back to its
query), and the check started.

**Run waits for the check.** While the check of the query the pane holds
now is in flight, the query cannot run (:meth:`TabDraft.cannot_run` says
so): what the check finds decides what runs (issues at their fields, or
names kept where available), so one query never has two outcomes by
timing. A check that could not read the metadata does not hold Run back
(the run checks again). A draft loaded from a sample, a file or the session
is checked as soon as it is loaded.

**Identity.** A check and a preview are jobs on the runner, owned by the
tab (nothing is delivered to a tab that has closed); each carries the
draft's revision and an operation number, and its outcome is dropped
unless both are still current: the newest change wins.
"""

from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass
from typing import Any, Optional

from cendat.contracts import Group, Query, Variables
from cendat.contracts.errors import SELECTION_UNKNOWN_GROUP, SELECTION_UNKNOWN_VARIABLE

from .change import Change, change_needs, product_change
from .compile import Compiled, FromQuery, Known, compile_draft, draft_from_query
from .model import Draft, read_draft
from .words import change_notice

log = logging.getLogger("cendat_gui.draft")

NONE = "none"
RUNNING = "running"
CLEAN = "clean"
ISSUES = "issues"
FAILED = "failed"
NO_KEY = "nokey"
#: A preview the service refused for the key given: the fix is another key.
KEY_REFUSED = "keyrefused"
READY = "ready"

#: Why Run waits while the check of the query is in flight.
CHECKING = "Checking the query against the product's metadata; Run waits for it"


@dataclass(frozen=True)
class CheckState:
    status: str = NONE  # none, running, clean, issues, failed
    issues: tuple = ()
    reason: Optional[str] = None  # why it could not be made
    revision: int = -1
    op: int = 0
    digest: Optional[str] = None


@dataclass(frozen=True)
class PreviewState:
    status: str = NONE  # none, running, ready, failed, nokey, keyrefused
    summary: Any = None  # PlanSummary
    warnings: tuple = ()  # texts
    reason: Optional[str] = None
    revision: int = -1
    op: int = 0
    digest: Optional[str] = None


def _gaps_of(query: Query, issues: tuple) -> set:
    """``(kind, name, vintage)`` of each issue that says a product lacks a
    variable or a group, read from the query by the issue's path."""
    out = set()
    for issue in issues:
        path = tuple(issue.path or ())
        if issue.code not in (SELECTION_UNKNOWN_VARIABLE, SELECTION_UNKNOWN_GROUP) or len(path) < 2:
            continue
        if path[0] != "targets" or not isinstance(path[1], int) or not 0 <= path[1] < len(query.targets):
            continue
        target = query.targets[path[1]]
        measures = target.measures
        if isinstance(measures, Group):
            out.add(("table", measures.name, target.product.vintage))
        elif isinstance(measures, Variables) and len(path) >= 5 and isinstance(path[4], int) \
                and 0 <= path[4] < len(measures.names):
            out.add(("variable", measures.names[path[4]], target.product.vintage))
    return out


class TabDraft:
    """See the module docstring."""

    def __init__(self, tab: Any, host: Any) -> None:
        self.tab = tab
        self.host = host
        self.draft = Draft()
        self.revision = 0
        self.compiled: Compiled = compile_draft(self.draft, Known.nothing())
        #: A query the draft cannot say (from a file): shown read-only, run
        #: as it is. ``fixed_reason`` says why.
        self.fixed: Optional[Query] = None
        self.fixed_reason: Optional[str] = None
        self.gaps: frozenset = frozenset()
        self.check = CheckState()
        self.preview = PreviewState()
        self.preview_open = False
        self.notice: Optional[str] = None
        self.undo: Optional[tuple] = None  # (draft before, text)
        self.pending_change: Optional[tuple] = None  # (dataset, vintages)
        self.asking: Optional[tuple] = None  # (next draft, Change): the dialog's question
        self.loaded: Optional[tuple] = None  # (revision, query) the draft was loaded from
        #: A Run or a preview was asked for while the draft was not
        #: complete: what is missing is said urgently until it compiles.
        self.asked = False
        self._ops = itertools.count(1)
        #: Outcomes of checks and previews dropped as no longer current (tests).
        self.dropped = 0
        self._check_job: Any = None
        self._preview_job: Any = None

    # -- reading ---------------------------------------------------------------------

    @property
    def query(self) -> Optional[Query]:
        """The query the pane holds: a fixed one, the compiled one, or,
        while the compile still waits for its reads, the query the draft was
        loaded from (a sample, a file, the session) when the draft has not
        been edited since."""
        if self.fixed is not None:
            return self.fixed
        if self.compiled.query is not None:
            return self.compiled.query
        if self.compiled.waiting and self.loaded is not None and self.loaded[0] == self.revision:
            return self.loaded[1]
        return None

    @property
    def can_run(self) -> bool:
        """The draft compiles (or a fixed query is held), its check has come
        back, and it found nothing: a check that could not read the
        metadata does not hold Run back (the run checks again)."""
        return self.cannot_run() is None

    @property
    def checking(self) -> bool:
        """The check of the query held now is in flight."""
        query = self.query
        return query is not None and self.check.status == RUNNING and self.check.digest == query.digest()

    def cannot_run(self) -> Optional[str]:
        """Why the tab's query cannot run now, in words, or None: the draft
        does not compile (the first thing missing), its check is in flight
        (:data:`CHECKING`), or the engine's check of this query found
        problems (the first, at its field)."""
        if self.query is None:
            from .words import needed

            return needed(self.compiled) or "The query is not complete."
        if self.checking:
            return CHECKING
        issues = self.issues()
        if issues:
            from ..errors import issue_at_field

            return issue_at_field(issues[0])
        return None

    def issues(self) -> tuple:
        """The last check's issues, when it was of the query now held."""
        query = self.query
        if self.check.status != ISSUES or query is None or self.check.digest != query.digest():
            return ()
        return self.check.issues

    def selection(self) -> Optional[dict]:
        """The tab's selection document for the session (None for a fixed
        query: the session's query holds it)."""
        return None if self.fixed is not None else self.draft.to_json()

    def known(self) -> Known:
        reads = self.host.reads

        def levels(dataset: str, vintage: int) -> Any:
            return reads.get(("levels", dataset, vintage))

        def members(dataset: str, vintage: int, table: str) -> Any:
            index = reads.get(("variables", dataset, vintage))
            return None if index is None else index.estimates(table)

        return Known(levels, members)

    # -- setting ------------------------------------------------------------------------

    def restore(self, selection: Any, query: Optional[Query]) -> None:
        """At session restore: the draft the session kept (or the one its
        query says, or the query held as it is)."""
        if selection is not None:
            draft, notice = read_draft(selection)
            self.notice = notice
            self._set(draft, query)
        elif query is not None:
            self.load_query(query, quiet=True)
        else:
            self._set(Draft())

    def load_query(self, query: Optional[Query], *, quiet: bool = False) -> FromQuery:
        """A query from a file or a sample: its draft when it can be said in
        the draft's terms, else held as it is (read-only, runnable)."""
        self.undo = None
        self.asking = None
        self.pending_change = None
        if query is None:
            self.fixed = self.fixed_reason = None
            self._set(Draft())
            return FromQuery(draft=Draft())
        found = draft_from_query(query)
        if found.draft is not None:
            self.fixed = self.fixed_reason = None
            self._set(found.draft, query)
        else:
            self.fixed = query
            self.fixed_reason = found.reason
            self.revision += 1
            self.check = CheckState()
            self._close_preview()
        return found

    def _set(self, draft: Draft, query: Optional[Query] = None) -> None:
        self.draft = draft
        self.revision += 1
        self.gaps = frozenset()
        self.loaded = (self.revision, query) if query is not None else None
        self.recompile(edited=True)

    def edit(self, draft: Draft, *, undo_text: Optional[str] = None, keep: bool = False) -> None:
        """The one way to edit (see the module docstring). ``undo_text``:
        the change can be undone (the draft before is kept); ``keep``: an
        Undo already offered stays (only the undo itself sets this)."""
        if draft == self.draft and self.fixed is None:
            return
        before = self.draft
        if self.fixed is not None:
            self.fixed = self.fixed_reason = None
        if draft.dataset != before.dataset:
            self.gaps = frozenset()
        self.undo = (before, undo_text) if undo_text else (self.undo if keep else None)
        self.notice = None
        self.draft = draft
        self.revision += 1
        self.recompile(edited=True)
        self.host.draft_changed(self.tab)

    def undo_change(self) -> bool:
        if self.undo is None:
            return False
        before, _ = self.undo
        self.undo = None
        self.edit(before)
        return True

    # -- compiling and checking ------------------------------------------------------------

    def recompile(self, *, edited: bool = False) -> None:
        if self.fixed is not None:
            return
        compiled = compile_draft(self.draft, self.known(), self.gaps)
        self.compiled = compiled
        if compiled.ok:
            self.asked = False
        self.host.reads.want((self.tab.id, "compile"), compiled.waiting, self._arrived, retry=edited)
        if compiled.query is not None or not compiled.waiting:
            # While the compile waits for a read, the controller keeps what
            # it holds (Run waits too, unless the draft is as it was loaded).
            if compiled.query != self.tab.controller.query:
                self.host.set_query(self.tab, compiled.query)
                self._close_preview()
        query = self.query
        if query is None:
            self._cancel_check()
            self.check = CheckState()
        elif self.check.digest != query.digest() or (edited and self.check.status == FAILED):
            self.start_check()

    def _arrived(self, key: tuple) -> None:
        if self.tab.closed:
            return
        if key in self.compiled.waiting:
            self.recompile()
        if self.pending_change is not None:
            self.resume_change()
        self.host.draft_changed(self.tab, write=False)

    def _cancel_check(self) -> None:
        if self._check_job is not None:
            self._check_job.cancel()
            self._check_job = None

    def start_check(self) -> None:
        query = self.query
        if query is None:
            return
        self._cancel_check()
        op = next(self._ops)
        revision = self.revision
        digest = query.digest()
        self.check = CheckState(RUNNING, revision=revision, op=op, digest=digest)
        engine = self.host.engine

        def work(token: Any) -> tuple:
            return engine.check(query, cancel=token)

        def done(outcome: Any) -> None:
            self._checked(outcome, op, revision, query)

        self._check_job = self.host.jobs.submit("check", work, done, owner=self.tab.owner)

    def _checked(self, outcome: Any, op: int, revision: int, query: Query) -> None:
        if self.tab.closed or op != self.check.op or revision != self.revision:
            self.dropped += 1
            return  # an older check: the newest change wins
        self._check_job = None
        digest = query.digest()
        if outcome.cancelled:
            self.check = CheckState()
        elif outcome.error is not None:
            from ..errors import describe

            self.check = CheckState(FAILED, reason=describe(outcome.error), revision=revision, op=op, digest=digest)
        elif not outcome.value:
            self.check = CheckState(CLEAN, revision=revision, op=op, digest=digest)
        else:
            issues = tuple(outcome.value)
            new = self._partial_gaps(_gaps_of(query, issues))
            if new - self.gaps:
                # Names some chosen vintages lack: kept where available.
                self.gaps = self.gaps | new
                self.check = CheckState()
                self.recompile()
                self.host.draft_changed(self.tab, write=False)
                return
            self.check = CheckState(ISSUES, issues=issues, revision=revision, op=op, digest=digest)
        self.host.draft_changed(self.tab, write=False)

    def _partial_gaps(self, found: set) -> frozenset:
        """Of ``found``, the gaps of names that some chosen vintage still has."""
        vintages = set(self.draft.vintages)
        every = set(self.gaps) | found
        out = set()
        for kind, name, vintage in found:
            missing = {v for k, n, v in every if k == kind and n == name} & vintages
            if missing and missing != vintages:
                out.add((kind, name, vintage))
        return frozenset(out)

    # -- the request plan's preview ----------------------------------------------------------

    def open_preview(self) -> None:
        self.preview_open = True
        query = self.query
        if query is None:
            self.asked = True
            self.preview = PreviewState()
            return
        digest = query.digest()
        if self.preview.digest == digest and self.preview.status in (RUNNING, READY):
            return
        if not self.host.has_key():
            self.preview = PreviewState(NO_KEY, revision=self.revision, digest=digest)
            return
        if self._preview_job is not None:
            self._preview_job.cancel()
        op = next(self._ops)
        revision = self.revision
        self.preview = PreviewState(RUNNING, revision=revision, op=op, digest=digest)
        engine = self.host.engine
        settings = self.host.run_settings

        def work(token: Any) -> tuple:
            plan = engine.plan(query, settings=settings, cancel=token)
            # Only the counts and the warnings are kept, never the plan.
            return plan.summary(settings.retries), tuple(w.message for w in plan.warnings)

        def done(outcome: Any) -> None:
            if self.tab.closed or op != self.preview.op or revision != self.revision:
                return
            self._preview_job = None
            if outcome.cancelled:
                self.preview = PreviewState()
            elif outcome.error is not None:
                from ..errors import describe, key_refused, needs_key

                # A key refused is told apart from no key by the error's
                # code: the words differ, the fix (the key dialog) is the same.
                if key_refused(outcome.error):
                    status = KEY_REFUSED
                else:
                    status = NO_KEY if needs_key(outcome.error) else FAILED
                self.preview = PreviewState(status, reason=describe(outcome.error), revision=revision, op=op,
                                            digest=digest)
            else:
                summary, warnings = outcome.value
                self.preview = PreviewState(READY, summary=summary, warnings=warnings, revision=revision, op=op,
                                            digest=digest)
            self.host.draft_changed(self.tab, write=False)

        self._preview_job = self.host.jobs.submit("preview", work, done, owner=self.tab.owner)

    def key_changed(self) -> None:
        """The key changed: an open preview that said there was no key, or
        that the key was refused, is made again for the query held now. A
        plan already made stays until the query changes."""
        if not self.preview_open or self.preview.status not in (NO_KEY, KEY_REFUSED):
            return
        self.preview = PreviewState()
        self.open_preview()
        self.host.draft_changed(self.tab, write=False)

    def close_preview(self) -> None:
        self.preview_open = False
        self._close_preview()

    def _close_preview(self) -> None:
        """The preview no longer belongs to the query: it is closed."""
        if self._preview_job is not None:
            self._preview_job.cancel()
            self._preview_job = None
        if self.preview.status != NONE:
            self.preview_open = False
        self.preview = PreviewState()

    # -- changing the product ---------------------------------------------------------------

    def choose_product(self, dataset: str, vintages: tuple) -> str:
        """Choose a product family: at once into a draft with nothing chosen
        from a product (its newest vintage as a start); otherwise once what
        the new family has is read: at once (with Undo) when nothing is
        lost, else the pane asks (:attr:`asking`). Returns ``set``,
        ``reading``, ``done`` or ``ask``."""
        draft = self.draft
        if dataset == draft.dataset:
            return ""
        if draft.dataset is None and not (draft.vintages or draft.tables or draft.variables):
            years = tuple(v for v in draft.vintages if v in vintages) or ((vintages[-1],) if vintages else ())
            self.edit(draft.with_dataset(dataset).with_vintages(years))
            return "set"
        self.pending_change = (dataset, tuple(vintages))
        self.asking = None
        return self.resume_change()

    def resume_change(self) -> str:
        if self.pending_change is None:
            return ""
        dataset, vintages = self.pending_change
        needs = change_needs(self.draft, dataset, vintages)
        reads = self.host.reads
        reads.want((self.tab.id, "change"), needs, self._arrived, retry=True)
        following, change = product_change(self.draft, dataset, vintages, reads.get)
        if following is None:
            if any(k in reads.failed for k in needs):
                self.pending_change = None
                reads.forget((self.tab.id, "change"))
                self.notice = f"What {dataset} offers could not be read, so the product was not changed."
                return ""
            return "reading"
        self.pending_change = None
        reads.forget((self.tab.id, "change"))
        if change.loses:
            self.asking = (following, change)
            return "ask"
        self.edit(following, undo_text=change_notice(change))
        return "done"

    def answer_change(self, accept: bool) -> None:
        asking, self.asking = self.asking, None
        if asking is not None and accept:
            following, change = asking
            self.edit(following, undo_text=change_notice(change))
        else:
            self.host.draft_changed(self.tab, write=False)

    # -- closing ---------------------------------------------------------------------------

    def close(self) -> None:
        self._cancel_check()
        if self._preview_job is not None:
            self._preview_job.cancel()
        reads = self.host.reads
        for part in ("compile", "change", "pane"):
            reads.forget((self.tab.id, part))


__all__ = ["CHECKING", "CheckState", "PreviewState", "TabDraft", "Change"]
