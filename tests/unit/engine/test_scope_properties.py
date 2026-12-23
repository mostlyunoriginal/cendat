"""Properties of resolving a scope, over generated worlds.

Each property runs a fixed number of seeded cases (see
:mod:`.scope_worlds`; case ``n`` is the same however many are run). The
sweep of a property skips nothing silently: it counts the cases it ran and
those today's engine got right, and asserts that the failing case numbers
among the default ones are none, so a new failure is noticed. The smallest
failing case once found for each property is kept as a test of its own.

Every run of the engine is bounded (:data:`.scope_drive.RUN_TIMEOUT`); a
world has at most :data:`.scope_worlds.MAX_PLACES` places.

``CENDAT_SCOPE_SWEEP=<factor>`` multiplies every count (the default factor
1 runs 460 cases in about 16 seconds); the cases beyond the default ones
are reported as a warning, with their failing numbers.
Every failing case is put in a family by :func:`.scope_worlds.classify`
(a: a named code settled by an empty wildcard reply; b: a listing left out a
child a clause names; c: a named code lost after a failed listing, which a
fresh run keeps; d: an internal-error placeholder; e: a join left empty);
the sweep prints the count of each, and fails on any failure.
``CENDAT_SCOPE_SEED`` changes the seed. A named place is confirmed by a
request of its own even when a wildcard reply covering it came back
empty.

What no test here demands: a listing that falsely answers "nothing here"
(or leaves out a child no clause names), with no later reply to contradict
it, cannot be detected by any client; the same holds for a data reply that
leaves out a place no clause names. The fault models that include them
(:func:`~.scope_worlds.check_contradiction`,
:func:`~.scope_worlds.check_dropped_from_wildcards`) demand only what a
client can know.
"""

from __future__ import annotations

import os
import random
import time
import warnings

import pytest

from . import scope_drive as D
from . import scope_oracles as O
from . import scope_worlds as W

DEFAULT_SEED = 20261220
SEED = int(os.environ.get("CENDAT_SCOPE_SEED", str(DEFAULT_SEED)))
FACTOR = max(1, int(os.environ.get("CENDAT_SCOPE_SWEEP", "1")))

#: Cases per property at the default factor.
COUNTS = {
    "healthy": 60,
    "healthy_named": 60,
    "reorder": 40,
    "monotone": 40,
    "failed_listings": 100,
    "short_named_listings": 40,
    "contradiction": 40,
    "dropped_from_wildcards": 40,
    "named_never_complete_unmet": 40,
}

@pytest.mark.parametrize("prop", list(COUNTS))
def test_property_sweep(prop):
    default = COUNTS[prop]
    total = default * FACTOR
    started = time.monotonic()
    failing = []
    first_problem = {}
    families: dict = {}
    unexplained = []
    for n in range(total):
        spec, problems, _ = W.run_case_number(SEED, prop, n)
        if problems:
            failing.append(n)
            first_problem.setdefault(n, (spec.describe(), problems[0]))
            for family in W.case_families(problems):
                families[family] = families.get(family, 0) + 1
                if family == W.OTHER:
                    unexplained.append((n, spec.describe(), problems[:3]))
    elapsed = time.monotonic() - started
    counts = ", ".join(f"{f[:1]}={families[f]}" for f in W.FAMILIES if f in families) or "none"
    report = (f"{prop}: seed {SEED}, {total} cases, {total - len(failing)} right, {elapsed:.1f}s; "
              f"families {counts}; failing {failing}")
    print(report)
    if unexplained:
        detail = "\n".join(f"  case {n}: {d}\n    {p}" for n, d, p in unexplained[:5])
        pytest.fail(f"{report}\n  {len(unexplained)} failures of no known family (a new family?):\n{detail}")
    if total > default:
        beyond = [n for n in failing if n >= default]
        warnings.warn(f"{report}; beyond the default {default}: {beyond}", stacklevel=1)
    within = [n for n in failing if n < default]
    if within:
        detail = "\n".join(f"  case {n}: {first_problem[n][0]}\n    {first_problem[n][1]}" for n in within[:5])
        pytest.fail(f"{report}\n  failures {within}\n{detail}")


# --------------------------------------------------------------------------
# The smallest failing case once found for each property
# --------------------------------------------------------------------------


def _spec(levels, places, clauses, *, extra=(), wildcards=(), listings=None, drop=()):
    tree = O.Tree(levels, places, extra)
    return W.Spec(tree, clauses, tuple(wildcards), D.Faults(listings=dict(listings or {}), drop=frozenset(drop)))


L3 = ("state", "county", "tract")


def _assert_holds(prop, spec, defect):
    """Assert that the property holds; ``defect`` is the problem the case
    once showed, and a failure without it fails the test outright."""
    problems, summary = W.check(prop, spec, random.Random(0))
    if problems and not any(defect in p for p in problems):
        pytest.fail(f"not the known defect ({defect!r}): {summary}\n  " + "\n  ".join(problems))
    assert not problems, f"{summary}\n  " + "\n  ".join(problems)


def test_smallest_healthy_named_seed_20261220_case_10():
    """Truthful replies, nothing wrong. County 01 of state 01 exists and has
    no tracts; the scope is all of state 01, and tract 01 anywhere. The rows
    are right (none); the named place 01/01/01 is never asked for."""
    spec = _spec(L3, [("02", "03", "02")], [{"state": ("01",)}, {"tract": ("01",)}], extra=[("01", "01")])
    _assert_holds("healthy_named", spec, "named codes with no row, no negative answer and not owed: [('01', '01', '01')]")


def test_smallest_failed_listings_seed_20261220_case_99():
    clauses = [{"state": ("03",), "county": ("01",)}, {}, {"county": ("01",), "tract": ("02",)}]
    spec = _spec(L3, [("03", "01", "03")], clauses, listings={("state", ()): "fail"})
    _assert_holds("failed_listings", spec, "retry: named codes unmet that the fresh run meets: [('03', '01', '02')]")


def test_smallest_short_named_listings_seed_20261220_case_7():
    spec = _spec(L3, [("02", "02", "03")], [{"state": ("02",)}, {"tract": ("02",)}], listings={("state", ()): ("02",)})
    _assert_holds("short_named_listings", spec, "retry: named codes unmet that the fresh run meets: [('02', '02', '02')]")


def test_smallest_dropped_from_wildcards_seed_20261220_case_17():
    """Case 17 shrunk, then one place fewer by hand: the only tract of
    county 03/01 is named by a clause and left out of the wildcard reply,
    which is then empty."""
    spec = _spec(L3, [("03", "01", "01")], [{}, {"tract": ("01",)}], drop=[("03", "01", "01")])
    _assert_holds("dropped_from_wildcards", spec, "first run: complete, but missing [('03', '01', '01')]")


def test_smallest_named_never_complete_unmet_seed_20261220_case_3():
    spec = _spec(L3, [("01", "01", "02")], [{"tract": ("02",)}, {}], extra=[("01", "02")],
                 listings={("county", ("01",)): "fail"})
    _assert_holds("named_never_complete_unmet", spec, "retry1: complete with named codes unmet: [('01', '02', '02')]")


def test_smallest_short_named_listings_losing_a_row_seed_20261220_case_18():
    spec = _spec(L3, [("01", "03", "03")], [{}, {"county": ("03",), "tract": ("01",)}],
                 listings={("county", ("01",)): ("03",)})
    _assert_holds("short_named_listings", spec, "first run: complete, but missing [('01', '03', '03')]")


@pytest.mark.parametrize("prop", ["retry_chains"])
def test_lineage_sweep(prop, tmp_path):
    """Independent positive evidence, including replies preceding cancellation."""
    started = time.monotonic()
    failures = []
    count = 32 * FACTOR
    for n in range(count):
        try:
            _chain(n, tmp_path)
        except Exception as exc:
            failures.append((n, str(exc)[:400]))
    print(f"{prop}: seed {SEED}, {count} cases, {count - len(failures)} right, "
          f"{time.monotonic() - started:.1f}s, failing {[n for n, _ in failures]}")
    assert not failures, failures[:3]


def _chain(n, tmp_path):
    from cendat.contracts import ALL, RetrySelector
    from cendat.engine import load_result
    from cendat.testing import Gate

    from .test_place_evidence import Held, cancelled
    from .test_scope_walk_engine import WAIT, _engine
    from .test_shared_discovery import GEOMETRY, ONCE, same_product, tree

    rng = random.Random(SEED + n)
    # Each generated county has a tract. The first truthful listing of
    # states or counties gives the client enough information to recover.
    cancel = n % 4 == 0
    case = Held(tree("111", "211"), [{}]) if cancel else same_product([{"state": "1"}])
    parts = [case] if cancel else case.parts
    geography, data = {}, {}
    result = None
    steps = rng.randint(2, 4)
    with _engine(case) as engine:
        for step in range(steps + 1):
            healthy = step == steps
            # The first measure drops a row that the second supplies.
            # The other family stops after a successful state listing.
            for i, part in enumerate(parts):
                part.trace.clear()
                part.armed = not healthy
                skip = rng.choice([None, "fail", "empty", ("2",)]) if step else None
                path = ("state", ()) if cancel else ("county", ("1",))
                drop = {tuple("121")} if not cancel and i == 0 and (not step or rng.choice([True, False])) else set()
                part.faults = D.Faults(listings={path: skip}, drop=drop)
            if step == 0:
                if cancel:
                    case.gate, case.hold = Gate(), ("lookup", "1")
                run = engine.start(case.query, settings=ONCE)
            else:
                if rng.choice([True, False]):
                    folder = tmp_path / f"{n}-{step}"
                    result.save(folder)
                    result.close()
                    result = load_result(folder)
                which = RetrySelector()
                if not healthy and result.resolution.finished and rng.choice([True, False]):
                    owed = result.coverage.unresolved()
                    which = RetrySelector(partitions=(rng.choice(owed).id,)) if owed else GEOMETRY
                run = engine.retry(result, settings=ONCE, which=which)
                result.close()
            result = cancelled(case, run) if step == 0 and cancel else run.result(timeout=WAIT)
            # These fakes deliver validated rows with no rejected chunks.
            # Their traces record responses before coverage is constructed.
            current = {("1",)} if not cancel else set()
            for part in parts:
                for send in part.trace:
                    prefix = tuple(c[0] for _, c in send.within if c is not ALL)
                    assert not prefix or prefix in current, (step, send, current)
                    assert send.codes is ALL
                    if send.failed:
                        continue
                    if send.kind == "lookup":
                        answers = {prefix + (c,) for c in send.answered}
                        current.update(answers)
                    else:
                        answers = send.answered
                        for address in answers:
                            data.setdefault(address, set()).add(run.id)
                    for a in answers:
                        for k in range(1, len(a) + 1):
                            geography.setdefault(a[:k], set()).add(run.id)
            for w in getattr(result.coverage, "witnesses", ()):
                assert all(w.source.run in data[address] for address in w.addresses)
            for d in result.coverage.discoveries:
                for code, source, _ in d.evidence:
                    assert source in geography[d.prefix + (code,)], (step, d, geography)
                if d.outcome in ("found", "empty"):
                    assert not any(len(p) == len(d.prefix) + 1 and p[:-1] == d.prefix and p[-1] not in d.found
                                   for p in geography), (step, d, geography)
            for s in result.sets:
                held = {tuple(row[-3:]) for row in s.page(0, s.n_rows).rows} if s.n_rows else set()
                if result.complete:
                    assert data.keys() <= held, (step, data, held)
                if healthy:
                    assert result.complete and held == parts[0].tree.places, (step, held, result.failures)
        result.close()
