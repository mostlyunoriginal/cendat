"""The acceptance exercise has teeth: deliberately wrong engines fail it.

Each wrong engine is the reference engine with one behavior broken by
patching it for the length of one test. Each must fail a named scenario of
the exercise, and the test says which check caught it. The scenarios
themselves pass against the correct engine (``test_acceptance.py``).

Also here: the exercise's files import only the contracts, the public names
of the engine package and the harness interface.
"""

from __future__ import annotations

import ast
import dataclasses
import sys
import threading
from pathlib import Path

import pytest

from cendat import engine as engine_package
from cendat.contracts import FailureRecord, Issue, Progress, RunFinished, RunSettings
from cendat.engine import checks as checks_module
from cendat.engine import credential as credential_module
from cendat.engine import ledger as ledger_module
from cendat.engine import run as run_module
from cendat.engine import store as store_module
from cendat.testing import ReferenceEngine, ReferenceHarness
from cendat.testing import engine as reference
from cendat.testing import harness as harness_interface

from . import acceptance as A

HERE = Path(__file__).resolve().parent


# --------------------------------------------------------------------------
# Wrong engines
# --------------------------------------------------------------------------


def drops_a_returned_row(mp):
    settle = reference._Execution._settle_rows

    def wrong(self, ws, p, header, rows, nbytes):
        return settle(self, ws, p, header, rows[:-1] if len(rows) > 1 else rows, nbytes)

    mp.setattr(reference._Execution, "_settle_rows", wrong)


def duplicates_a_row(mp):
    settle = reference._Execution._settle_rows

    def wrong(self, ws, p, header, rows, nbytes):
        return settle(self, ws, p, header, list(rows) + list(rows[:1]), nbytes)

    mp.setattr(reference._Execution, "_settle_rows", wrong)


def reports_complete_with_a_partition_unanswered(mp):
    end = reference._Execution._end

    def wrong(self, ws, state, **kw):
        if state == "failed":
            return end(self, ws, "empty", rows=0)
        return end(self, ws, state, **kw)

    mp.setattr(reference._Execution, "_end", wrong)


def _answered_leaves(coverage):
    return tuple(pc.id for pc in coverage.partitions if pc.is_leaf and pc.data == "answered")


def requests_settled_partitions_again(mp):
    needs_of = ledger_module.retry_needs
    carry = ledger_module.carry_settled

    def needs(coverage, selector=ledger_module.RetrySelector(), *, key_replaced=True):
        out = needs_of(coverage, selector, key_replaced=key_replaced)
        return dataclasses.replace(out, data=out.data + _answered_leaves(coverage))

    def carried(coverage):
        out = carry(coverage)
        again = set(_answered_leaves(coverage))
        return dataclasses.replace(out, settled=tuple(p for p in out.settled if p not in again))

    mp.setattr(ledger_module, "retry_needs", needs)
    mp.setattr(ledger_module, "carry_settled", carried)


def skips_an_outstanding_partition(mp):
    needs_of = ledger_module.retry_needs

    def needs(coverage, selector=ledger_module.RetrySelector(), *, key_replaced=True):
        out = needs_of(coverage, selector, key_replaced=key_replaced)
        return dataclasses.replace(out, data=out.data[1:])

    mp.setattr(ledger_module, "retry_needs", needs)


def ignores_cancel(mp):
    mp.setattr(run_module.Run, "cancel", lambda self: None)


def exceeds_the_shared_limit(mp):
    init = ReferenceEngine.__init__

    def wrong(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self._in_flight = threading.BoundedSemaphore(1_000)

    mp.setattr(ReferenceEngine, "__init__", wrong)


def frees_a_cancelled_sends_place_at_once(mp):
    linger = reference.Wire.linger

    def wrong(self, gate, clock, deadline, release):
        release()
        linger(self, gate, clock, deadline, lambda: None)

    mp.setattr(reference.Wire, "linger", wrong)


def _wrap_callbacks(mp, wrap):
    start, retry = ReferenceEngine.start, ReferenceEngine.retry

    def wrong_start(self, what, *, settings=RunSettings(), on_event=None):
        return start(self, what, settings=settings, on_event=wrap(on_event) if on_event else None)

    def wrong_retry(self, result, *, on_event=None, **kwargs):
        return retry(self, result, on_event=wrap(on_event) if on_event else None, **kwargs)

    mp.setattr(ReferenceEngine, "start", wrong_start)
    mp.setattr(ReferenceEngine, "retry", wrong_retry)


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
    mp.setattr(reference._Execution, "_keep_arrived_chunks", lambda self: None)


def settles_a_missing_code_without_confirming_it(mp):
    do = reference._Execution._do

    def wrong(self, ws):
        if ws.work.kind == "confirm":
            self._end(ws, "empty", rows=0)
            return None
        return do(self, ws)

    mp.setattr(reference._Execution, "_do", wrong)


def reverses_the_rows_of_each_reply(mp):
    settle = reference._Execution._settle_rows

    def wrong(self, ws, p, header, rows, nbytes):
        return settle(self, ws, p, header, list(rows)[::-1], nbytes)

    mp.setattr(reference._Execution, "_settle_rows", wrong)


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
    mp.setattr(reference._Driver, "_missing_boundaries", staticmethod(lambda *args: None))


def settles_a_header_only_table_unchecked(mp):
    """A table with a header and no rows is taken as an empty answer
    without its header being checked."""
    table, lookup = checks_module.check_table, checks_module.check_lookup

    def wrong_table(header, rows, expected):
        if isinstance(header, (list, tuple)) and isinstance(rows, (list, tuple)) and not rows:
            return checks_module.Checked(tuple(header), ())
        return table(header, rows, expected)

    def wrong_lookup(header, rows, request):
        if isinstance(rows, (list, tuple)) and not rows:
            return ()
        return lookup(header, rows, request)

    mp.setattr(checks_module, "check_table", wrong_table)
    mp.setattr(checks_module, "check_lookup", wrong_lookup)


def checks_only_the_runs_own_key(mp):
    mp.setattr(reference._Context, "keys", lambda self: () if self.credential is None else (self.credential,))


def redacts_only_the_message(mp):
    def wrong(value, redact):
        if isinstance(value, Issue):
            return dataclasses.replace(value, message=redact(value.message))
        if isinstance(value, FailureRecord):
            return dataclasses.replace(value, reason=redact(value.reason))
        return value

    mp.setattr(credential_module, "redact_record", wrong)


WRONG_ENGINES = [
    (drops_a_returned_row, A.exercise_complete_cases, "rows"),
    (duplicates_a_row, A.exercise_complete_cases, "rows"),
    (reports_complete_with_a_partition_unanswered, A.exercise_wrong_columns, "rows"),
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
    (settles_a_header_only_table_unchecked, A.exercise_header_only_replies, "rows"),
    (checks_only_the_runs_own_key, A.exercise_key_echoed_from_another_live_run, "key"),
    (redacts_only_the_message, A.exercise_key_set_during_a_run, "key"),
]


@pytest.mark.parametrize("wrong, scenario, check", WRONG_ENGINES,
                         ids=[f"{w.__name__}-{s.__name__.removeprefix('exercise_')}" for w, s, _ in WRONG_ENGINES])
def test_a_wrong_engine_fails_the_exercise(wrong, scenario, check, monkeypatch, tmp_path):
    # A wrong engine shows itself at once; waiting longer for what must not
    # happen only makes the catch certain.
    monkeypatch.setattr(A, "QUIET", 5.0)
    monkeypatch.setattr(A, "CANCEL_SECONDS", 0.5)
    wrong(monkeypatch)
    harness = ReferenceHarness()
    try:
        with pytest.raises(A.AcceptanceFailure) as info:
            scenario(harness, tmp_path)
    finally:
        A.close_sessions()
        monkeypatch.undo()
        harness.close()
    print(f"{wrong.__name__}: caught by '{info.value.check}' in {scenario.__name__}: {info.value}")
    assert info.value.check == check, str(info.value)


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
