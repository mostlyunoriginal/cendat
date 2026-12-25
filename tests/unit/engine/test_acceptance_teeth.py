"""The acceptance exercise has teeth: deliberately wrong engines fail it.

Each wrong engine is the engine with one behavior broken by patching it
for the length of one test, on the harness its scenario runs on in the
exercise: the production assembly, or the scripted reference engine for the
scenarios :data:`cendat.testing.world_harness.SCRIPTED` names and for the
wrong engines that bend the metadata request only a scripted source has the
engine send (:data:`SCRIPTED_TEETH`). Each must fail a named scenario of
the exercise, and the test says which check caught it. The scenarios
themselves pass against the correct engine (``test_acceptance.py``).

Also here: the exercise's files import only the contracts, the public names
of the engine package and the harness interface.
"""

from __future__ import annotations

import ast
import dataclasses
import os
import re
import sys
from pathlib import Path

import pytest

from cendat import engine as engine_package
from cendat.contracts import ALL, Feature, FailureRecord, Issue, ProductRef, Progress, RunFinished, RunSettings
from cendat.contracts.plan import ReplyTable, Request
from cendat.contracts.transport import request_url
from cendat.testing import transport as transport_module
from cendat.engine import archive as archive_module
from cendat.engine import checks as checks_module
from cendat.engine import credential as credential_module
from cendat.engine import ledger as ledger_module
from cendat.engine import run as run_module
from cendat.engine import store as store_module
from cendat.engine.core import CoreEngine
from cendat.testing import ReferenceHarness, WorldHarness
from cendat.testing.world_harness import SCRIPTED
from cendat.engine import driver as driver_module
from cendat.engine import execute as execute_module
from cendat.engine import supervisor as supervisor_module
from cendat.engine import resolve as resolve_module
from cendat.engine import planner as planner_module
from cendat.testing import harness as harness_interface

from . import acceptance as A

HERE = Path(__file__).resolve().parent


# --------------------------------------------------------------------------
# Wrong engines
# --------------------------------------------------------------------------


def _changes_the_rows_that_settle(mp, change):
    """The rows of a table that passed its checks are changed, all at once,
    by ``change(execution, partition, header, rows)`` before they settle:
    the rows each intake stages are held back, and handed to its staging,
    changed, when the leaf settles."""
    held: dict = {}
    stage, put = execute_module._Intake.stage, execute_module._Arriving.put
    settle = execute_module._Execution._settle_rows

    def hold(self, rows):
        held.setdefault(id(self), []).extend(rows)

    def hold_arriving(self, rows):
        return hold(self, rows) if self.settles else put(self, rows)

    def wrong(self, ws, p, header, intake, replies=None):
        rows = change(self, p, header, held.pop(id(intake), []))
        intake.kept = 0
        for i in range(0, len(rows), 256):
            if isinstance(intake, execute_module._Arriving):
                intake.kept += len(rows[i:i + 256])
                assert put(intake, rows[i:i + 256]) is None
            else:
                stage(intake, rows[i:i + 256])
        return settle(self, ws, p, header, intake, replies)

    mp.setattr(execute_module._Intake, "stage", hold)
    mp.setattr(execute_module._Arriving, "put", hold_arriving)
    mp.setattr(execute_module._Execution, "_settle_rows", wrong)


def drops_a_returned_row(mp):
    _changes_the_rows_that_settle(mp, lambda self, p, header, rows: rows[:-1] if len(rows) > 1 else rows)


def duplicates_a_row(mp):
    _changes_the_rows_that_settle(mp, lambda self, p, header, rows: list(rows) + list(rows[:1]))


def reports_complete_with_a_partition_unanswered(mp):
    end = execute_module._Execution._end

    def wrong(self, ws, state, **kw):
        if state == "failed":
            return end(self, ws, "empty", rows=0)
        return end(self, ws, state, **kw)

    mp.setattr(execute_module._Execution, "_end", wrong)


def _answered_leaves(coverage):
    return tuple(pc.id for pc in coverage.partitions if pc.is_leaf and pc.data == "answered")


def requests_settled_partitions_again(mp):
    needs_of = ledger_module.retry_needs
    carry = ledger_module.carry_settled

    def needs(coverage, selector=ledger_module.RetrySelector(), **kw):
        out = needs_of(coverage, selector, **kw)
        return dataclasses.replace(out, data=out.data + _answered_leaves(coverage))

    def carried(coverage):
        out = carry(coverage)
        again = set(_answered_leaves(coverage))
        return dataclasses.replace(out, settled=tuple(p for p in out.settled if p not in again))

    mp.setattr(ledger_module, "retry_needs", needs)
    mp.setattr(ledger_module, "carry_settled", carried)


def skips_an_outstanding_partition(mp):
    needs_of = ledger_module.retry_needs

    def needs(coverage, selector=ledger_module.RetrySelector(), **kw):
        out = needs_of(coverage, selector, **kw)
        return dataclasses.replace(out, data=out.data[1:])

    mp.setattr(ledger_module, "retry_needs", needs)


def ignores_cancel(mp):
    mp.setattr(run_module.Run, "cancel", lambda self: None)


def exceeds_the_shared_limit(mp):
    init = CoreEngine.__init__

    def wrong(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self._supervisor._send_limit = 1_000

    mp.setattr(CoreEngine, "__init__", wrong)


def frees_a_cancelled_sends_place_at_once(mp):
    # A send its run stopped waiting for leaves the register at once, while
    # it is still on the wire.
    mp.setattr(supervisor_module.Activity, "linger", lambda self: self.end())


def _wrap_callbacks(mp, wrap):
    start, retry = CoreEngine.start, CoreEngine.retry

    def wrong_start(self, what, *, settings=RunSettings(), on_event=None):
        return start(self, what, settings=settings, on_event=wrap(on_event) if on_event else None)

    def wrong_retry(self, result, *, on_event=None, **kwargs):
        return retry(self, result, on_event=wrap(on_event) if on_event else None, **kwargs)

    mp.setattr(CoreEngine, "start", wrong_start)
    mp.setattr(CoreEngine, "retry", wrong_retry)


def emits_an_event_after_run_finished(mp):
    def wrap(on_event):
        def deliver(event):
            on_event(event)
            if isinstance(event, RunFinished):
                on_event(Progress(run_id=event.run_id, seq=event.seq + 1, at=event.at, done=0, total=0, estimated=False))

        return deliver

    _wrap_callbacks(mp, wrap)


def emits_events_out_of_order(mp):
    def wrap(on_event):
        held = []

        def deliver(event):
            if event.seq == 2 and not held:
                held.append(event)
                return
            on_event(event)
            if held and event.seq == 3:
                on_event(held.pop())

        return deliver

    _wrap_callbacks(mp, wrap)


def loses_a_fragment_at_cancel(mp):
    mp.setattr(execute_module._Execution, "_keep_arrived_chunks", lambda self: None)


def settles_a_missing_code_without_confirming_it(mp):
    do = execute_module._Execution._do

    def wrong(self, ws):
        if ws.work.kind == "confirm":
            self._end(ws, "empty", rows=0)
            return None
        return do(self, ws)

    mp.setattr(execute_module._Execution, "_do", wrong)


def reverses_the_rows_of_each_reply(mp):
    _changes_the_rows_that_settle(mp, lambda self, p, header, rows: list(rows)[::-1])


def interleaves_the_rows_of_two_replies(mp):
    page = store_module.StoredSet.page

    def wrong(self, start, stop, *, columns=None, typed=False):
        out = page(self, start, stop, columns=columns, typed=typed)
        segments = list(self.segments)
        if len(segments) < 2 or segments[0].n_rows < 2:
            return out
        a, b = segments[0].n_rows, segments[1].n_rows
        first, second, order = list(range(a)), list(range(a, a + b)), []
        while first or second:
            order += first[:1] + second[:1]
            first, second = first[1:], second[1:]
        order += list(range(a + b, self.n_rows))
        rows = tuple(page(self, order[i], order[i] + 1, columns=columns, typed=typed).rows[0] for i in range(out.start, out.stop))
        return dataclasses.replace(out, rows=rows)

    mp.setattr(store_module.StoredSet, "page", wrong)


def asks_again_for_every_boundary_of_a_partition(mp):
    mp.setattr(driver_module._Driver, "_missing_boundaries", staticmethod(lambda *args: None))


def settles_a_header_only_table_unchecked(mp):
    """A table with a header and no rows is taken as an empty answer
    without its header being checked."""
    table, lookup = checks_module.check_table, checks_module.check_lookup

    def wrong_table(header, rows, expected):
        if isinstance(header, (list, tuple)) and isinstance(rows, (list, tuple)) and not rows:
            return checks_module.Checked(tuple(header), ())
        return table(header, rows, expected)

    def wrong_lookup(header, rows, request, **kwargs):
        if isinstance(rows, (list, tuple)) and not rows:
            return ()
        return lookup(header, rows, request, **kwargs)

    mp.setattr(checks_module, "check_table", wrong_table)
    mp.setattr(checks_module, "check_lookup", wrong_lookup)


def checks_only_the_runs_own_key(mp):
    mp.setattr(resolve_module._Context, "keys", lambda self: () if self.credential is None else (self.credential,))


def redacts_only_the_message(mp):
    def wrong(value, redact):
        if isinstance(value, Issue):
            return dataclasses.replace(value, message=redact(value.message))
        if isinstance(value, FailureRecord):
            return dataclasses.replace(value, reason=redact(value.reason))
        return value

    mp.setattr(credential_module, "redact_record", wrong)


def publishes_a_query_holding_a_key_set_meanwhile(mp):
    """The query is not checked again when its result is published, and
    only the message of an issue or failure is redacted: a key set during
    the run, which the query uses as a name, is published."""
    redacts_only_the_message(mp)
    mp.setattr(driver_module._Driver, "_query_holds_key", lambda self: False)


def _without_self_checks(mp):
    """The engine's own checks before publication switched off: the
    exercise must catch the wrong answer itself."""
    mp.setattr(ledger_module, "ledger_problems", lambda result: ())
    mp.setattr(ledger_module, "rows_problems", lambda result: ())
    mp.setattr(ledger_module, "result_problems", lambda result: ())
    mp.setattr(ledger_module, "derive_coverage", lambda owed, partitions, work, **kw:
               ledger_module.build_coverage(owed.intents, partitions, work, **kw))


def settles_an_expectation_from_an_empty_wildcard_reply(mp):
    """An empty reply to a wildcard leaf is taken as the answer for every
    named place it covers: nothing is checked."""
    settled = execute_module._Execution._settled_empty

    def wrong(self, ws, p):
        if p.codes is ALL and p.expect:
            self._end(ws, "empty", rows=0)
            return
        settled(self, ws, p)

    mp.setattr(execute_module._Execution, "_settled_empty", wrong)
    _without_self_checks(mp)


def accepts_a_checks_row_for_a_place_its_reply_had(mp):
    """Every place a wildcard leaf expects is checked, whether its reply
    showed it or not, and the check's rows are kept beside the reply's."""
    note = execute_module._Intake.note

    def wrong(self, rows):
        note(self, rows)
        self.hit.clear()

    mp.setattr(execute_module._Intake, "note", wrong)
    _without_self_checks(mp)


def carries_a_root_the_fresh_walk_does_not_produce(mp):
    """A retry matches an earlier root to a fresh one by its prefix and codes
    alone: a root whose expected places changed is carried as it was."""
    identity = ledger_module.root_identity

    def wrong(p, columns):
        return identity(dataclasses.replace(p, expect=()), columns)

    mp.setattr(ledger_module, "root_identity", wrong)
    _without_self_checks(mp)


def calls_a_contradicted_listing_complete(mp):
    """A listing that a reply contradicts keeps its answer as if it were
    all there is."""
    mp.setattr(ledger_module, "mark_conflicts", lambda discoveries, shown: tuple(discoveries))
    _without_self_checks(mp)


def accepts_a_join_after_a_failed_chunk(mp):
    """Chunks are joined though one failed: its columns are left null."""
    join = execute_module._Execution._join

    def wrong(self, ws):
        deps = [self.states[d] for d in ws.work.depends_on]
        failed = [d for d in deps if d.state not in ("answered", "empty")]
        arrived = [d for d in deps if d.work.id in self.chunks]
        if failed and arrived:
            chunk = self.chunks[arrived[0].work.id]
            header, rows = chunk.header, chunk.rows()
            geo = list(self.query.targets[ws.target].level.hierarchy)
            at = [list(header).index(g) for g in geo]
            for d in failed:
                get = [n for n in d.work.expects.columns if n not in geo]
                # Identifiers copied from a chunk that arrived; the failed chunk's measures left null.
                cells = [list(header).index(n) if n in ("GEO_ID", "NAME") and n in header else None for n in get]
                self.chunks[d.work.id] = execute_module._Chunk.of_rows(
                    get + geo, [tuple(None if q is None else r[q] for q in cells) + tuple(r[q] for q in at) for r in rows])
                d.state, d.failure = "answered", None
        return join(self, ws)

    mp.setattr(execute_module._Execution, "_join", wrong)
    _without_self_checks(mp)


def trusts_a_saved_results_intents_on_retry(mp):
    """A retry plans with the intents a saved result says it had, and the
    loader believes the file."""
    mp.setattr(driver_module._Driver, "_retry_intents", lambda self, parent: tuple(parent.coverage.intents))
    mp.setattr(archive_module, "_derived_problems", lambda result, plans: None)
    _without_self_checks(mp)


def reads_a_sets_state_from_the_manifest(mp):
    """A set's state is what the file records, and the loader believes it."""
    mp.setattr(store_module.StoredSet, "state", property(lambda self: self._given_state))
    mp.setattr(archive_module, "_derived_problems", lambda result, plans: None)


def replaces_every_data_requests_vintage(mp):
    """Every data request goes out for vintage 1901 of its product."""
    send = resolve_module._Context.send

    def wrong(self, ws, kind, target, path, codes, chunk=None, request=None, check=None, **kw):
        if request is not None and request.endpoint == "data":
            request = dataclasses.replace(request, product=dataclasses.replace(request.product, vintage=1901))
        return send(self, ws, kind, target, path, codes, chunk, request, check, **kw)

    mp.setattr(resolve_module._Context, "send", wrong)


def replaces_each_boundary_layer_and_drops_its_filters(mp):
    """Every boundary request goes to layer 9999, with no filters."""
    send = resolve_module._Context.send

    def wrong(self, ws, kind, target, path, codes, chunk=None, request=None, check=None, **kw):
        if request is not None and request.tiger is not None:
            request = dataclasses.replace(request, tiger=dataclasses.replace(request.tiger, layer=9999, filters=()))
        return send(self, ws, kind, target, path, codes, chunk, request, check, **kw)

    mp.setattr(resolve_module._Context, "send", wrong)


TRIANGLE = '{"type":"Polygon","coordinates":[[[0,0],[1,0],[0,1],[0,0]]]}'


def returns_one_triangle_for_every_boundary(mp):
    """Every boundary kept is the same triangle, with the bounds the true
    shape had."""
    reconcile = checks_module.reconcile_features

    def wrong(held, refused, items):
        features, out = reconcile(held, refused, items)
        return {k: Feature(geoid=f.geoid, geojson=TRIANGLE, bounds=f.bounds) for k, f in features.items()}, out

    mp.setattr(checks_module, "reconcile_features", wrong)


def records_status_599_on_success(mp):
    """A successful attempt is recorded with status 599."""
    attempt = resolve_module._Context.attempt

    def wrong(self, ws, outcome, **kw):
        if outcome in ("ok", "empty"):
            kw["status"] = 599
        return attempt(self, ws, outcome, **kw)

    mp.setattr(resolve_module._Context, "attempt", wrong)


def discards_every_microdata_reply(mp):
    """Every microdata reply is dropped: the schema is said to be unknown and
    the work finished as empty."""
    settle = execute_module._Execution._settle_rows

    def wrong(self, ws, p, header, intake, replies=None):
        if self.query.targets[p.target].product.dataset == "test/micro":
            self.columns = (None,)
            return self._end(ws, "empty", rows=0)
        return settle(self, ws, p, header, intake, replies)

    mp.setattr(execute_module._Execution, "_settle_rows", wrong)


def plans_every_product_by_the_first_targets_levels(mp):
    """Every target is resolved and planned with the first target's level
    record (which parents may stay a wildcard)."""
    from cendat.testing import world_case as cases

    make = cases.world_case

    def wrong(world, query, name="case"):
        case = make(world, query, name)
        case.levels = (case.levels[0],) * len(case.levels)
        return case

    mp.setattr(cases, "world_case", wrong)


# -- Wrong engines at the transport: what leaves the engine, and what it
# -- makes of a reply. The engine is not patched; its transport is wrapped.


def _wrap_the_transport(mp, request=None, context=None, reply=None):
    """Every send passes through ``request`` (the request as the engine
    sends it), ``context`` (who the engine says the send belongs to) and
    ``reply`` (the reply as the engine reads it); each returns a
    replacement, or None to leave it."""
    send = transport_module.FakeTransport.send

    def wrong(self, req, ctx):
        if request is not None:
            req = request(req) or req
        if context is not None:
            ctx = context(ctx) or ctx
        out = send(self, req, ctx)
        if reply is not None:
            out = reply(req, out) or out
        return out

    mp.setattr(transport_module.FakeTransport, "send", wrong)


def sends_a_data_request_for_every_metadata_request(mp):
    """Every geography metadata request goes out as a data request: the
    counties of state 72 in ACS 5-year 2023."""
    other = Request(endpoint="data", product=ProductRef(dataset="acs/acs5", vintage=2023), get=("NAME",),
                    for_=("county", ALL), in_=(("state", ("72",)),))
    _wrap_the_transport(mp, request=lambda r: other if r.endpoint == "geography" else None)


def asks_for_the_metadata_of_another_product(mp):
    """Every geography metadata request is for a product no query of the
    scenario names."""
    other = ProductRef(dataset="test/large", vintage=2022)
    _wrap_the_transport(mp, request=lambda r: dataclasses.replace(r, product=other) if r.endpoint == "geography" else None)


def asks_for_names_it_drops(mp):
    """``NAME`` is added to every data request that has room for it and
    lacks it, and the column is dropped from the reply before the engine
    reads it."""
    added = set()

    def request(r):
        if r.endpoint == "data" and r.group is None and "NAME" not in r.get and len(r.get) < 50:
            out = dataclasses.replace(r, get=tuple(r.get) + ("NAME",))
            added.add(request_url(out))
            return out
        return None

    def reply(r, out):
        if request_url(r) not in added or out.table is None or "NAME" not in out.table.header:
            return None
        k = list(out.table.header).index("NAME")
        table = ReplyTable(header=tuple(h for i, h in enumerate(out.table.header) if i != k),
                           rows=tuple(tuple(c for i, c in enumerate(row) if i != k) for row in out.table.rows))
        return dataclasses.replace(out, table=table)

    _wrap_the_transport(mp, request=request, reply=reply)


def says_every_retry_is_attempt_one(mp):
    """Every send is described to the transport as attempt 1 of its work."""

    def context(ctx):
        if ctx.trace is not None and ctx.trace.attempt != 1:
            return dataclasses.replace(ctx, trace=dataclasses.replace(ctx.trace, attempt=1))
        return None

    _wrap_the_transport(mp, context=context)


def joins_chunks_by_row_position(mp):
    """The chunks of columns of a partition are joined row by row, in the
    order each reply gave them, instead of by geography."""
    join = execute_module._join_tables

    def wrong(chunks, target, feed, **kw):
        problem = join(chunks, target, lambda rows: None, **kw)
        if problem is not None:
            return problem
        header = []
        sources = []
        for k, (_wid, chunk) in enumerate(chunks):
            for i, name in enumerate(chunk.header):
                if name not in header:
                    header.append(name)
                    sources.append((k, i))
        rows = [[row for batch in chunk.batches() for row in batch] for _wid, chunk in chunks]
        out = [tuple(rows[k][j][i] for k, i in sources) for j in range(len(rows[0]))]
        for a in range(0, len(out), 256):
            feed(out[a:a + 256])
        return None

    mp.setattr(execute_module, "_join_tables", wrong)


def looks_up_the_first_boundary_for_every_identifier(mp):
    """``geometry.feature(id)`` returns the first boundary held whenever
    the one asked for is held."""

    def wrong(self, geoid):
        if geoid not in self._features:
            return None
        return next(iter(self._features.values()))

    mp.setattr(store_module.StoredGeometry, "feature", wrong)


def _forged_county(sent):
    """The send as it would read had it asked for county 003 where it asked
    for 001."""
    swap = {"001": "003"}

    def predicate(m):
        return m.group(1) + ",".join(swap.get(c, c) for c in m.group(2).split(","))

    url = re.sub(r"(for=county(?:%3A|:))([0-9,*]+)", predicate, sent.url)
    codes = tuple(sorted({swap.get(c, c) for c in sent.codes}))
    out = dataclasses.replace(sent, url=url, codes=codes)
    if getattr(sent, "for_", None) is not None:
        out = dataclasses.replace(out, for_=(sent.for_[0], tuple(swap.get(c, c) for c in sent.for_[1])))
    return out


def reports_a_send_for_county_003_it_made_for_001(mp):
    """The trace the harness reports says county 003 where the send asked
    for county 001 (and not for 003): the record of a send that did not
    happen as recorded."""
    sends = transport_module.FakeTransport.sends

    def forged(self, *args, **kwargs):
        return tuple(_forged_county(s) if s.kind == "data" and s.level == "county" and isinstance(s.codes, tuple)
                     and "001" in s.codes and "003" not in s.codes else s for s in sends(self, *args, **kwargs))

    mp.setattr(transport_module.FakeTransport, "sends", forged)


def records_a_request_it_did_not_send(mp):
    """The ledger says the first data request of every run asked for a
    column called ``UNASKED``; the request sent asked for what the plan
    said."""
    records = execute_module._Execution._records

    def wrong(self):
        out = list(records(self))
        for k, r in enumerate(out):
            if r.work.kind == "data" and r.work.request is not None and r.run == self.ctx.run_id:
                forged = dataclasses.replace(r.work.request, get=("UNASKED",))
                out[k] = dataclasses.replace(r, work=dataclasses.replace(r.work, request=forged))
                break
        return out

    mp.setattr(execute_module._Execution, "_records", wrong)


def merges_identical_microdata_rows(mp):
    """Identical rows of one reply are kept once (a microdata place's
    repeated observations collapse)."""
    _changes_the_rows_that_settle(mp, lambda self, p, header, rows: list(dict.fromkeys(tuple(r) for r in rows)))


def lists_by_name_whatever_the_product(mp):
    """Every listing asks for ``NAME``, whether or not the product has it
    (the product without names refuses it)."""
    real = planner_module.lookup_work
    mp.setattr(planner_module, "lookup_work", lambda n, target, path, level, column="NAME": real(n, target, path, level))


def reads_its_facts_again_when_it_plans(mp):
    """A run reads its metadata again when it plans, from whatever
    generation the catalog is at then: its facts come from two
    generations."""
    real = resolve_module._Context.initial_plan

    def wrong(self, resolution):
        self.use_facts(self.engine._facts(self.facts.query))
        return real(self, resolution)

    mp.setattr(resolve_module._Context, "initial_plan", wrong)


#: The wrong engines that bend the scripted metadata: the metadata request
#: the engine sends only for a scripted source (one that reads no metadata
#: itself), or the scripted source's own facts. They run on the scripted
#: reference engine.
SCRIPTED_TEETH = ("sends_a_data_request_for_every_metadata_request", "asks_for_the_metadata_of_another_product",
                  "plans_every_product_by_the_first_targets_levels")

#: The checks of the trace, which a wrong engine may be run without, to
#: show that the checks of the result catch it too.
TRACE_CHECKS = ("check_trace", "check_requests")

WRONG_ENGINES = [
    # Wrong requests, wrong replies and wrong records, each caught against
    # the trace or the world.
    (replaces_every_data_requests_vintage, A.exercise_complete_cases, "requests"),
    (replaces_every_data_requests_vintage, A.exercise_complete_cases, "complete", TRACE_CHECKS),
    (replaces_each_boundary_layer_and_drops_its_filters, A.exercise_boundaries, "requests"),
    (replaces_each_boundary_layer_and_drops_its_filters, A.exercise_boundaries, "complete", TRACE_CHECKS),
    (returns_one_triangle_for_every_boundary, A.exercise_boundaries, "boundaries"),
    (records_status_599_on_success, A.exercise_complete_cases, "trace"),
    (discards_every_microdata_reply, A.exercise_complete_cases, "trace"),
    (discards_every_microdata_reply, A.exercise_complete_cases, "rows", TRACE_CHECKS),
    (plans_every_product_by_the_first_targets_levels, A.exercise_products_with_different_levels, "complete"),
    # The trace catches these first; without it, the checks of the result
    # still do.
    (drops_a_returned_row, A.exercise_complete_cases, "trace"),
    (drops_a_returned_row, A.exercise_complete_cases, "rows", TRACE_CHECKS),
    (duplicates_a_row, A.exercise_complete_cases, "trace"),
    (duplicates_a_row, A.exercise_complete_cases, "complete", TRACE_CHECKS),
    (reports_complete_with_a_partition_unanswered, A.exercise_wrong_columns, "trace"),
    (reports_complete_with_a_partition_unanswered, A.exercise_wrong_columns, "rows", TRACE_CHECKS),
    (accepts_a_join_after_a_failed_chunk, A.exercise_chunk_fails_then_retry, "trace"),
    (accepts_a_join_after_a_failed_chunk, A.exercise_chunk_fails_then_retry, "rows", TRACE_CHECKS),
    (trusts_a_saved_results_intents_on_retry, A.exercise_saved_intents_are_not_authority, "requests"),
    (trusts_a_saved_results_intents_on_retry, A.exercise_saved_intents_are_not_authority, "retry-sends", TRACE_CHECKS),

    (requests_settled_partitions_again, A.exercise_budget_reached, "retry-sends"),
    (skips_an_outstanding_partition, A.exercise_budget_reached, "retry-sends"),
    (ignores_cancel, A.exercise_cancel_before_geometry, "cancel"),
    (exceeds_the_shared_limit, A.exercise_two_runs_share_the_limit, "shared-limit"),
    (exceeds_the_shared_limit, A.exercise_three_runs_share_a_limit_of_two, "shared-limit"),
    (frees_a_cancelled_sends_place_at_once, A.exercise_cancelled_send_keeps_its_place, "cancelled-send-place"),
    (emits_an_event_after_run_finished, A.exercise_complete_cases, "events"),
    (emits_events_out_of_order, A.exercise_complete_cases, "events"),
    (loses_a_fragment_at_cancel, A.exercise_cancel_after_first_chunk, "kept"),
    (settles_a_missing_code_without_confirming_it, A.exercise_missing_code_confirmed_empty, "confirmation"),
    (reverses_the_rows_of_each_reply, A.exercise_complete_cases, "row-order"),
    (interleaves_the_rows_of_two_replies, A.exercise_complete_cases, "row-order"),
    (asks_again_for_every_boundary_of_a_partition, A.exercise_geometry_retry_asks_only_for_missing, "retry-sends"),
    (settles_a_header_only_table_unchecked, A.exercise_header_only_replies, "coverage"),
    (checks_only_the_runs_own_key, A.exercise_key_echoed_from_another_live_run, "key"),
    (publishes_a_query_holding_a_key_set_meanwhile, A.exercise_key_set_during_a_run, "key"),
    # The rules of the walk: a named place is checked whatever a wildcard
    # reply says, a check's rows are only those its reply did not show, a
    # retry carries only roots the fresh walk makes, and a contradicted
    # listing is never complete.
    (settles_an_expectation_from_an_empty_wildcard_reply, A.exercise_expected_place_checked_after_an_empty_wildcard_reply,
     "confirmation"),
    (accepts_a_checks_row_for_a_place_its_reply_had, A.exercise_complete_cases, "rows"),
    (carries_a_root_the_fresh_walk_does_not_produce, A.exercise_contradicted_listing, "rows"),
    (calls_a_contradicted_listing_complete, A.exercise_contradicted_listing, "rows"),
    (reads_a_sets_state_from_the_manifest, A.exercise_saved_state_is_not_authority, "export"),
    # What left the engine, matched to the plan's work and to what the
    # query permits; attempts, the join and lookups by identifier.
    (sends_a_data_request_for_every_metadata_request, A.exercise_complete_cases, "requests"),
    (asks_for_the_metadata_of_another_product, A.exercise_complete_cases, "requests"),
    (asks_for_names_it_drops, A.exercise_join_fails_then_retry, "requests"),
    (asks_for_names_it_drops, A.exercise_chunks_joined_by_place, "requests"),
    (says_every_retry_is_attempt_one, A.exercise_malformed_replies, "trace"),
    (joins_chunks_by_row_position, A.exercise_complete_cases, "rows"),
    (joins_chunks_by_row_position, A.exercise_chunks_joined_by_place, "rows"),
    (looks_up_the_first_boundary_for_every_identifier, A.exercise_boundaries, "boundaries"),
    (reports_a_send_for_county_003_it_made_for_001, A.exercise_missing_code_confirmed_empty, "trace"),
    (records_a_request_it_did_not_send, A.exercise_complete_cases, "trace"),
    (merges_identical_microdata_rows, A.exercise_complete_cases, "trace"),
    (merges_identical_microdata_rows, A.exercise_complete_cases, "rows", TRACE_CHECKS),
    # The metadata a run is told: listings ask for a column the product
    # has, and one run's facts are of one generation.
    (lists_by_name_whatever_the_product, A.exercise_complete_cases, "complete"),
    (reads_its_facts_again_when_it_plans, A.exercise_refresh_during_a_run, "generation"),
]


def _id(entry) -> str:
    wrong, scenario = entry[0], entry[1]
    return f"{wrong.__name__}-{scenario.__name__.removeprefix('exercise_')}" + ("-without-the-trace" if len(entry) > 3 else "")


@pytest.mark.parametrize("entry", WRONG_ENGINES, ids=[_id(e) for e in WRONG_ENGINES])
def test_a_wrong_engine_fails_the_exercise(entry, monkeypatch, tmp_path):
    wrong, scenario, check = entry[:3]
    # A wrong engine shows itself at once; waiting longer for what must not
    # happen only makes the catch certain.
    monkeypatch.setattr(A, "QUIET", 5.0)
    monkeypatch.setattr(A, "CANCEL_SECONDS", 0.5)
    for name in entry[3] if len(entry) > 3 else ():
        monkeypatch.setattr(A, name, lambda *args, **kwargs: None)
    wrong(monkeypatch)
    scripted = scenario.__name__.removeprefix("exercise_") in SCRIPTED or wrong.__name__ in SCRIPTED_TEETH
    harness = ReferenceHarness() if scripted else WorldHarness()
    try:
        with pytest.raises(A.AcceptanceFailure) as info:
            scenario(harness, tmp_path)
    finally:
        A.close_sessions()
        monkeypatch.undo()
        harness.close()
    print(f"{wrong.__name__}: caught by '{info.value.check}' in {scenario.__name__}: {info.value}")
    assert info.value.check == check, str(info.value)


def test_every_scenario_kept_on_the_scripted_source_is_one_of_the_exercise():
    from . import test_acceptance

    assert set(SCRIPTED) <= {s.__name__.removeprefix("exercise_") for s in test_acceptance.SCENARIOS}
    assert set(SCRIPTED_TEETH) <= {entry[0].__name__ for entry in WRONG_ENGINES}


# --------------------------------------------------------------------------
# What the exercise may import
# --------------------------------------------------------------------------

EXERCISE_FILES = ("acceptance.py", "test_acceptance.py", "test_acceptance_generated.py")


def _imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, None, 0
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                yield node.module or "", alias.name, node.level


@pytest.mark.parametrize("name", EXERCISE_FILES)
def test_the_exercise_imports_only_the_contracts_the_engine_interface_and_the_harness_interface(name):
    public_engine = set(engine_package.__all__)
    interface = set(harness_interface.__all__)
    for module, item, level in _imports(HERE / name):
        top = module.split(".")[0]
        where = f"{name}: {module} {item or ''}".strip()
        if level:
            assert module == "acceptance" or (module == "" and item == "acceptance"), where
        elif module == "cendat.contracts":
            pass
        elif module == "cendat.engine":
            assert item in public_engine, where
        elif module == "cendat.testing.harness":
            assert item in interface, where
        else:
            assert top in sys.stdlib_module_names or top == "pytest", where


@pytest.mark.parametrize("wrong", [False, True], ids=["the engine", "one that forgets its bytes"])
def test_the_bytes_of_a_reply_cut_off_and_never_asked_for_again_are_counted(monkeypatch, wrong):
    """The run is cancelled before the request could go out once more: its last
    attempt is cancelled, and its bytes had come."""
    if os.environ.get("CENDAT_TEST_WIDTH") == "1":
        pytest.skip("nothing goes out behind another then")
    from types import SimpleNamespace

    from cendat.engine import attempts, budget

    from .test_streams import longer
    from .window_kit import STATES, Bench

    allowance, settled, cut = budget.allowance, attempts._settled, 140 * 1024
    monkeypatch.setattr(budget, "allowance", lambda budgets, limit: allowance(budgets, limit)._replace(ceiling=cut))

    def forgets(ctx, sending, *a):
        before = ctx.received_bytes
        outcome = settled(ctx, sending, *a)
        if outcome.status == "cut":
            ctx.received_bytes = before
        return outcome

    if wrong:
        monkeypatch.setattr(attempts, "_settled", forgets)
    b = Bench(longer(STATES[2]))
    try:
        returned, send = [], b.engine.transport.send

        def sends(request, context):
            reply = send(request, context)
            returned.append(SimpleNamespace(work=context.trace.work, attempt=context.trace.attempt, nbytes=reply.bytes))
            return reply

        b.engine.transport.send = sends
        b.hold(STATES[1])
        b.hold(STATES[2])
        run = b.start(settings=RunSettings(max_workers=2))
        b.quiet(2)
        b.release(STATES[2])
        b.quiet(1)
        run.cancel()
        result = b.ended(run)
        last = next(w for w in result.coverage.work if w.work.id == "w000003").attempts[-1]
        assert (last.outcome, last.status, last.bytes) == ("cancelled", None, cut)
        tracked = A.Tracked(run, SimpleNamespace(snapshot=lambda: tuple(b.events)), 0)
        tracked.sends = tuple(returned)
        if wrong:
            with pytest.raises(A.AcceptanceFailure, match="the last Progress has"):
                A.check_events(tracked, result)
        else:
            A.check_events(tracked, result)
    finally:
        b.close()
