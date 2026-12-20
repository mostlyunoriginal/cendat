"""The acceptance exercise.

Written only against :class:`cendat.engine.Engine`, the contract types, the
archive functions and an :class:`~cendat.testing.AcceptanceHarness`, which
the ``harness`` fixture provides. Run against another engine by overriding
that fixture with the engine's own harness; nothing here changes.

After every step the ledger is checked for conservation: against the
result's own root partitions, and for a retry or a reloaded result against
the ledger of the result it came from, so that nothing asked for is lost or
covered twice through cancelling, retrying, saving or loading.
"""

import random
import threading

import pytest

from cendat.contracts import (
    ALL,
    Event,
    IncompleteResultError,
    Plan,
    Result,
    ResultSet,
    RunFinished,
    RunState,
    TableView,
    assert_conserved,
)
from cendat.engine import Engine, archive_info, load_result


def regions(result):
    """The regions a result's root partitions cover, by target."""
    out = {}
    for pc in result.coverage.partitions:
        p = pc.partition
        if p.split_from is None:
            out.setdefault(p.target, []).append((p.path, p.codes))
    return out


def conserved(result, origin=None):
    assert isinstance(result, Result)
    assert_conserved(regions(origin or result), result.coverage.partitions, work=result.coverage.work)
    leaves = [pc for pc in result.coverage.partitions if pc.is_leaf]
    assert all(pc.data in ("answered", "empty", "unresolved") for pc in leaves)
    assert result.complete == (not any(pc.unresolved for pc in leaves))
    assert result.complete == (result.failures == ()) or (not result.complete and result.failures)
    for i, s in enumerate(result.sets):
        assert isinstance(s, ResultSet) and s.target == result.query.targets[i]
        rows = sum(pc.rows for pc in leaves if pc.partition.target == i)
        assert s.n_rows == rows
    return result


def descendants(result, pid):
    out = {pid}
    grew = True
    while grew:
        grew = False
        for pc in result.coverage.partitions:
            if pc.partition.split_from in out and pc.id not in out:
                out.add(pc.id)
                grew = True
    return out


def open_partitions(earlier, later):
    """The partitions unresolved in ``earlier``, and every partition
    ``later`` split from them: all that a retry may ask for."""
    ids = set()
    for pc in earlier.coverage.unresolved():
        ids |= descendants(later, pc.id)
    return ids


def test_acceptance(harness, tmp_path):
    engine = harness.engine
    assert isinstance(engine, Engine)

    # 1. Resolve and preview; the preview is the plan, and it runs as shown.
    q = harness.query("lookups")
    plan = engine.plan(q)
    assert isinstance(plan, Plan) and plan.query == q
    summary = plan.summary()
    assert summary.lookups_sent >= 1 and summary.data_requests >= 1
    assert engine.plan(q).digest() == plan.digest()
    run = engine.start(plan)
    previewed = conserved(run.result(timeout=30))
    assert run.state == RunState.COMPLETED and previewed.plan_digest == plan.digest()
    assert run.plan() is plan

    # 2. Cancel during lookups: a result with no plan, every set present.
    gate = harness.hold("lookups", "lookup")
    run = engine.start(q)
    assert gate.wait_entered(10)
    run.cancel()
    cancelled = conserved(run.result(timeout=10))
    gate.release()
    assert run.state == RunState.CANCELLED and cancelled.plan_digest is None
    assert len(cancelled.sets) == len(q.targets)
    assert all(pc.reason == "cancelled" for pc in cancelled.coverage.unresolved())
    assert any(w.work.kind == "lookup" for w in cancelled.coverage.work)

    # 3. Cancel during execution: completed work is kept, the rest cancelled.
    small = harness.query("small")
    gate = harness.hold("small", "data")
    run = engine.start(small)
    assert gate.wait_entered(10)
    run.cancel()
    stopped = conserved(run.result(timeout=10))
    gate.release()
    assert run.state == RunState.CANCELLED and stopped.plan_digest is not None
    assert not stopped.complete
    assert {pc.reason for pc in stopped.coverage.unresolved()} == {"cancelled"}

    # 4. An incomplete run: coverage and failures say what is missing.
    flaky = harness.query("flaky")
    run = engine.start(flaky)
    first = conserved(run.result(timeout=30))
    assert run.state == RunState.INCOMPLETE and not first.complete
    assert first.failures and first.coverage.unresolved()
    for f in first.failures:
        assert set(f) >= {"stage", "kind", "url", "params", "status", "reason", "product", "vintage", "sumlev",
                          "level", "work_id", "attempts", "retryable"}
        assert "key" not in f["params"]
    summary = first.coverage.summary()
    assert summary.unresolved >= 1 and not summary.complete
    per_target = first.coverage.for_target(0)
    assert per_target.unresolved == summary.unresolved
    with pytest.raises(IncompleteResultError) as info:
        first.raise_for_incomplete()
    assert info.value.result is first

    # 5. Retry what failed: nothing settled is requested again.
    rerun = run.retry()
    retried = conserved(rerun.result(timeout=30), first)
    assert retried.parent_run_id == first.run_id and retried.complete and retried.failures == ()
    earlier = {w.work.id for w in first.coverage.work}
    assert earlier <= {w.work.id for w in retried.coverage.work}
    allowed = open_partitions(first, retried)
    new_work = [w for w in retried.coverage.work if w.work.id not in earlier]
    assert new_work and harness.sent(rerun.id)
    for w in new_work:
        assert set(w.work.partitions) <= allowed
    for sent in harness.sent(rerun.id):
        assert set(sent.partitions) <= allowed
    settled = [pc for pc in first.coverage.partitions if pc.is_leaf and pc.data in ("answered", "empty")]
    after = {pc.id: pc for pc in retried.coverage.partitions}
    for pc in settled:
        assert after[pc.id].data == pc.data and after[pc.id].rows == pc.rows

    # 5b. A branch whose parent could not be listed: the retry lists it,
    # refines the branch, and fetches each child; the ledger is conserved
    # against the first result's regions.
    relisted = harness.query("relisted")
    run = engine.start(relisted)
    unlisted = conserved(run.result(timeout=30))
    assert run.state == RunState.INCOMPLETE
    assert {pc.reason for pc in unlisted.coverage.unresolved()} == {"lookup_failed"}
    rerun = run.retry()
    listed = conserved(rerun.result(timeout=30), unlisted)
    assert listed.complete and listed[0].n_rows > 0
    for pc in unlisted.coverage.unresolved():
        children = [c.partition for c in listed.coverage.partitions if c.partition.split_from == pc.id]
        assert children and {c.found_by for c in children} != {None} and len({c.found_by for c in children}) == 1
        lookup = next(w for w in listed.coverage.work if w.work.id == children[0].found_by)
        assert lookup.work.kind == "lookup" and lookup.state == "answered"
        # Each child names a code where its parent had a wildcard, and keeps
        # every code its parent named.
        for c in children:
            assert all(v is ALL or v == cv for (_, v), (_, cv) in zip(pc.partition.path, c.path))
            assert any(v is ALL and cv is not ALL for (_, v), (_, cv) in zip(pc.partition.path, c.path))
    allowed = open_partitions(unlisted, listed)
    for sent in harness.sent(rerun.id):
        assert set(sent.partitions) <= allowed

    # 6. Page a large table, and read the combined view.
    large = harness.query("large")
    big = conserved(engine.start(large).result(timeout=60))
    assert big.complete and len(big.sets) >= 2
    s0 = big[0]
    assert s0.n_rows >= 10_000
    rng = random.Random(1)
    for start in [0, s0.n_rows - 100] + [rng.randrange(0, s0.n_rows - 100) for _ in range(20)]:
        page = s0.page(start, start + 100)
        assert len(page.rows) == 100 and page.start == start
    assert s0.page(s0.n_rows - 10, s0.n_rows + 50).stop == s0.n_rows
    typed = s0.page(0, 5, typed=True)
    assert all(isinstance(c, int) or c is None for c in typed.rows[0][:1])
    view = big.view()
    assert isinstance(view, TableView) and view.n_rows == sum(s.n_rows for s in big.sets)
    assert [c.name for c in view.columns][:4] == ["product", "vintage", "sumlev", "desc"]
    boundary = big[0].n_rows
    vpage = view.page(boundary - 2, boundary + 2)
    assert [r[1] for r in vpage.rows] == [str(big[0].target.product.vintage)] * 2 + [str(big[1].target.product.vintage)] * 2
    for k in (0, boundary - 1, boundary, view.n_rows - 1):
        i, row = view.row_id(k)
        own = big[i].page(row, row + 1).rows[0]
        assert view.page(k, k + 1).rows[0][4:4 + len(own)] == own
    assert sum(len(p) for p in view.batches(7_000)) == view.n_rows

    # 7. Link rows and features both ways.
    geo = conserved(engine.start(harness.query("geometry")).result(timeout=30))
    assert geo.data_complete and not geo.complete
    gs = geo[0]
    g = gs.geometry
    assert g is not None and g.unmatched_rows == geo.coverage.summary().rows_without_geometry > 0
    linked = 0
    for row in range(gs.n_rows):
        geoid = gs.geoid(row)
        feature = g.feature(geoid)
        if feature is not None:
            assert row in g.rows(geoid)
            linked += 1
    assert linked == g.matched_rows
    for feature in g.features():
        rows = g.rows(feature.geoid)
        assert rows and all(gs.geoid(r) == feature.geoid for r in rows)
        assert feature.geometry()["type"]
    assert any(f["stage"] == "geometry" for f in geo.failures)

    # 8. Save, reload, compare, and retry the reloaded result.
    info = first.save(tmp_path / "first")
    assert archive_info(tmp_path / "first").n_rows == info.n_rows == sum(s.n_rows for s in first.sets)
    assert first.estimate_archive_bytes() > 0
    loaded = load_result(tmp_path / "first")
    try:
        conserved(loaded, first)
        assert loaded.query == first.query and loaded.coverage == first.coverage
        assert loaded.failures == first.failures and loaded.notices == first.notices
        for a, b in zip(first.sets, loaded.sets):
            assert a.page(0, a.n_rows).rows == b.page(0, b.n_rows).rows
        assert [first.view().row_id(k) for k in range(first.view().n_rows)] == [
            loaded.view().row_id(k) for k in range(loaded.view().n_rows)
        ]
        again = conserved(engine.retry(loaded).result(timeout=30), first)
        assert again.complete and again.parent_run_id == loaded.run_id
        assert again.view().page(0, again.view().n_rows).rows == retried.view().page(0, retried.view().n_rows).rows
        again.close()
    finally:
        loaded.close()

    # 9. A callback that raises never breaks or stalls a run.
    calls = []
    called = threading.Event()

    def bad(event):
        calls.append(event)
        called.set()
        raise RuntimeError("a broken front end")

    run = engine.start(small, on_event=bad)
    assert conserved(run.result(timeout=30)).complete
    assert called.wait(10) and isinstance(calls[0], Event)

    # 10. Two runs at once on one engine; events stay with their run.
    gate = harness.hold("small", "data")
    streams = {"a": [], "b": []}
    done = threading.Event()

    def on_b(event):
        streams["b"].append(event)
        if isinstance(event, RunFinished):
            done.set()

    run_a = engine.start(small, on_event=streams["a"].append)
    assert gate.wait_entered(10)
    run_b = engine.start(harness.query("lookups"), on_event=on_b)
    result_b = conserved(run_b.result(timeout=30))
    assert result_b.complete and run_a.state == RunState.EXECUTING
    gate.release()
    result_a = conserved(run_a.result(timeout=30))
    assert result_a.complete and run_a.id != run_b.id
    assert done.wait(10)
    assert {e.run_id for e in streams["b"]} == {run_b.id}
    for name, stream in streams.items():
        assert [e.seq for e in stream] == list(range(1, len(stream) + 1)), name


def test_the_harness_names_its_queries(harness):
    for name in ("small", "lookups", "flaky", "large", "geometry", "relisted"):
        q = harness.query(name)
        assert q.targets and q.scope
    assert ALL is not None
