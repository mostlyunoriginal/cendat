"""The ledger against an enumerated model of a small geography.

The geography is plain data: three states, two to four counties each, two
or three tracts in each county. Counties may be asked for under a wildcard
state; tracts may be asked for under a wildcard county, but their state must
be listed first (a parent that cannot be a wildcard).

For random scopes (explicit lists, wildcards, overlapping clauses, omitted
parents, codes that do not exist), random lookup failures and empty lookups,
the walk of the geography builds the roots (one per leaf) and its listings;
then random sequences of splits (missing codes, batches), checks of the
places a wildcard leaf expects, and outcomes (answers, failures,
cancellations, retries in later runs) change the ledger. After every step:

* the leaves' patterns, enumerated against the geography, hold each place
  at most once, only places the brute-force answer to the query holds, and
  every such place except those under a listing still owed;
* the stored ledger equals the computation from the query: what
  :func:`~cendat.contracts.obligations` computes from the query and the
  recorded listings, checked by
  :func:`~cendat.contracts.obligation_problems` (roots, splits,
  conservation, the listings against their lookups), before and after the
  coverage and the evidence are saved as JSON and read back;
* a result is complete only when a brute-force count of the world says
  nothing is missing: every place the query asks for that exists is in a
  leaf answered (whose replies hold the world's places in its pattern), and
  no leaf settled empty holds a place that exists.

Replies are the world's, but a reply may omit a place whose code a clause
names (omitting any other place of a wildcard is not detectable): a leaf
is answered only when its reply shows every code it asks for and every
place it expects, or when each expected place its reply did not show was
checked by a request of its own; empty only when the reply holds nothing
and nothing of its pattern exists. So a lost obligation shows as a
"complete" result without a place the world has.

Run with other seeds by setting ``CENDAT_LEDGER_SEED`` (an integer, the
first seed of the batch); ``CENDAT_LEDGER_CASES`` sets how many.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import os
import random

import pytest

from cendat.contracts import (
    ALL,
    Attempt,
    Clause,
    Coverage,
    Expectation,
    FailureRecord,
    Intent,
    LevelRecord,
    Options,
    PlanLimitError,
    Query,
    Request,
    Resolution,
    Target,
    Variables,
    Work,
    WorkRecord,
    check_conservation,
    intents_for,
    leaf_partitions,
    obligation_problems,
    obligations,
    work_id,
)
from cendat.contracts._json import Reader
from cendat.contracts.obligations import read_resolution
from cendat.contracts.ledger_rules import pad
from cendat.contracts.scope_walk import walk
from cendat.engine import ledger as L

from .helpers import ACS5, COUNTY, TRACT

SEED = int(os.environ.get("CENDAT_LEDGER_SEED", "20261219"))
CASES = int(os.environ.get("CENDAT_LEDGER_CASES", "300"))

GEOGRAPHY = {
    "10": {"001": ["000100", "000200"], "003": ["000100", "000200", "000300"], "005": ["000100", "000300"]},
    "44": {"001": ["000100", "000200", "000300"], "003": ["000200", "000300"], "005": ["000100", "000200"], "007": ["000100", "000400"]},
    "72": {"001": ["000100", "000200"], "009": ["000100", "000200", "000300"]},
}
MISSING = {"state": ["99"], "county": ["999"], "tract": ["999999"]}

LEVELS = {
    "tract": LevelRecord(product=ACS5, level=TRACT, wildcard=("county",)),
    "county": LevelRecord(product=ACS5, level=COUNTY, wildcard=("state",)),
}
RUNS = [f"r-{k:016x}" for k in range(1, 40)]
#: The variable the model's query asks for, and so the one its data
#: requests name.
VARIABLE = "B01001_001E"


# --------------------------------------------------------------------------
# The model
# --------------------------------------------------------------------------


def geography_points(level):
    if level == "county":
        return {(s, c) for s, counties in GEOGRAPHY.items() for c in counties}
    return {(s, c, t) for s, counties in GEOGRAPHY.items() for c, tracts in counties.items() for t in tracts}


def children_of(path):
    """The codes listed under ``path`` (explicit codes, outermost first)."""
    node = GEOGRAPHY
    for code in path:
        node = node.get(code) if isinstance(node, dict) else None
        if node is None:
            return []
    return sorted(node) if isinstance(node, (dict, list)) else []


def clause_points(clause, names):
    values = [clause.where_map.get(n, ALL) for n in names]
    out = []
    for combo in itertools.product(*[v if v is not ALL else (None,) for v in values]):
        if None not in combo:
            out.append(combo)
    return out


def universe(clauses, level):
    """The geography's places, and the places a clause names outright
    (codes that do not exist count, so a ledger cannot lose them)."""
    names = LEVELS[level].level.hierarchy
    points = set(geography_points(level))
    for _, c in clauses:
        points.update(clause_points(c, names))
    return points


def brute_force(clauses, level, points):
    names = LEVELS[level].level.hierarchy
    out = set()
    for p in points:
        for _, c in clauses:
            w = c.where_map
            if all(w.get(n, ALL) is ALL or p[i] in w[n] for i, n in enumerate(names)):
                out.add(p)
                break
    return out


def extent_points(partition, width, points):
    bases = [pad(b, width) for b in partition.bases()]

    def inside(pattern, p):
        return all(v is ALL or v == x for v, x in zip(pattern, p))

    return {p for p in points if any(inside(b, p) for b in bases)}


# --------------------------------------------------------------------------
# A ledger under random operations
# --------------------------------------------------------------------------


class Model:
    def __init__(self, rng, level):
        self.rng = rng
        self.level = level
        self.record = LEVELS[level]
        self.names = self.record.level.requires
        self.width = len(self.names) + 1
        self.next_work = 1
        self.run = 0
        self.lookups = []
        self.work = []
        self.records = []  # every record, in the order the runs made them
        self.clauses = self.random_clauses()
        self.query = Query(targets=(Target(product=ACS5, level=self.record.level, measures=Variables(names=(VARIABLE,))),),
                           scope=tuple(c for _, c in self.clauses), options=Options())
        self.points = universe(self.clauses, level)
        self.expected = brute_force(self.clauses, level, self.points)
        self.world = geography_points(level)
        names = LEVELS[level].level.hierarchy
        self.named_places = {p for p in self.world for _, c in self.clauses
                             if c.where_map.get(names[-1], ALL) is not ALL
                             and all(c.where_map.get(n, ALL) is ALL or p[i] in c.where_map[n] for i, n in enumerate(names))}
        self.fail_rate = rng.choice([0.0, 0.3, 0.6])
        self.discoveries: tuple = ()
        self.returned: dict = {}  # leaf id -> the places its latest answered replies held
        self.partitions = list(self.resolve())
        self.resolution = Resolution(wildcards=(self.record.wildcard,), unique_rows=(True,), geometry=(False,))

    # -- clauses and lookups -------------------------------------------------

    def random_codes(self, level, pool):
        rng = self.rng
        roll = rng.random()
        if roll < 0.35:
            return None  # omitted
        if roll < 0.45:
            return "*"
        choices = list(pool) + MISSING[level]
        return sorted(rng.sample(choices, k=min(len(choices), rng.randint(1, 3))))

    def random_clauses(self):
        rng = self.rng
        out = []
        for i in range(rng.randint(1, 3)):
            where = {}
            states = self.random_codes("state", GEOGRAPHY)
            if states is not None:
                where["state"] = states
            counties = self.random_codes("county", sorted({c for s in GEOGRAPHY.values() for c in s}))
            if counties is not None:
                where["county"] = counties
            if self.level == "tract":
                tracts = self.random_codes("tract", sorted({t for s in GEOGRAPHY.values() for c in s.values() for t in c}))
                if tracts is not None:
                    where["tract"] = tracts
            out.append((i, Clause(where=where) if where else Clause(where=())))
        return out

    def new_work_id(self):
        wid = work_id(self.next_work)
        self.next_work += 1
        return wid

    def lookup_record(self, level, path, state, found=()):
        wid = self.new_work_id()
        request = Request(endpoint="data", product=ACS5, get=("NAME",), for_=(level, ALL),
                          in_=tuple((n, (c,)) for n, c in path))
        work = Work(id=wid, kind="lookup", partitions=(), request=request, expects=Expectation(path=path))
        failure = None
        outcome = "ok" if state == "answered" else "empty" if state == "empty" else "retryable"
        if state == "failed":
            failure = FailureRecord(stage="discovery", kind="lookup_failed", reason="r", work_id=wid)
        attempts = (Attempt(n=1, at=0.0, seconds=0.0, outcome=outcome, kind=None if state != "failed" else "server_error"),)
        return WorkRecord(work=work, state=state, attempts=attempts, failure=failure, found=tuple(found),
                          run=RUNS[self.run])

    def answer(self, level, path):
        if self.rng.random() < self.fail_rate:
            return None
        return children_of([c for _, c in path])

    def resolve(self):
        made = {}

        def lookup(level, path):
            answer = self.answer(level, path)
            state = "failed" if answer is None else "answered" if answer else "empty"
            self.lookups.append(self.lookup_record(level, path, state, answer or ()))
            self.records.append(self.lookups[-1])
            made[tuple(c for _, c in path)] = self.lookups[-1].work.id
            return answer

        w = walk(self.record, self.clauses, lookup, budget=10_000)
        self.discoveries = tuple(dataclasses.replace(d, work=made[d.prefix]) for d in w.discoveries)
        self.walked = w
        return leaf_partitions([w])

    # -- the ledger ------------------------------------------------------------

    def leaves(self):
        return L.leaves(self.partitions)

    def owed_points(self):
        """The places under a listing still owed, at a code it did not find."""
        owed = [d for d in self.discoveries if d.owed]
        return {p for p in self.points if any(d.under(p) for d in owed)}

    def check(self, where):
        seen = {}
        for leaf in self.leaves():
            for p in extent_points(leaf, self.width, self.points):
                assert p not in seen, f"{where}: {p} is in both {seen[p]} and {leaf.id}"
                seen[p] = leaf.id
        assert set(seen) <= self.expected, f"{where}: leaves cover {sorted(set(seen) - self.expected)[:5]}, which is not asked for"
        lost = self.expected - set(seen) - self.owed_points()
        assert not lost, f"{where}: {sorted(lost)[:5]} are in no leaf and under no listing still owed"
        # The stored ledger is the computation from the query, before and
        # after it is saved and read back.
        owed = obligations(self.query, self.resolution, self.discoveries)
        assert owed.intents == intents_for(self.query)
        problems = obligation_problems(owed, self.partitions, self.records)
        assert problems == (), f"{where}: {problems}"
        cov = self.coverage()
        loaded = Coverage.from_json(json.loads(json.dumps(cov.to_json())))
        r = Reader()
        resolution = r.finish(read_resolution(r, json.loads(json.dumps(self.resolution.to_json())), ()))
        assert loaded == cov and resolution == self.resolution
        assert obligation_problems(obligations(self.query, resolution, loaded.discoveries), loaded.partitions,
                                   loaded.work) == (), where
        self.check_complete(cov, where)

    def check_complete(self, cov, where):
        """Complete only when the world says nothing is missing."""
        if not cov.complete:
            return
        held = set()
        for pc in cov.partitions:
            if not pc.is_leaf:
                continue
            places = extent_points(pc.partition, self.width, self.world)
            if pc.data == "empty":
                assert not places, f"{where}: {pc.id} is settled empty but holds {sorted(places)[:3]}"
            held |= self.returned.get(pc.id, set()) if pc.data == "answered" else set()
        lacking = (self.expected & self.world) - held
        assert not lacking, f"{where}: complete, but {sorted(lacking)[:3]} are missing"
        assert not any(d.owed for d in cov.discoveries), f"{where}: complete with a listing still owed"

    def requestable(self, p):
        if not p.requestable:
            return False
        loose = [n for n, c in pad_path(p, self.names) if c is ALL]
        return not loose or (p.codes is ALL and all(n in self.record.wildcard for n in loose))

    # -- operations -----------------------------------------------------------

    def step(self):
        rng = self.rng
        leaves = list(self.leaves())
        if not leaves:
            return "none"
        op = rng.choice(["missing", "batch", "check", "outcome", "outcome"])
        getattr(self, "op_" + op)(rng.choice(leaves))
        return op

    def add(self, kids):
        self.partitions.extend(kids)

    def op_missing(self, leaf):
        """A reply lacked some of an explicit leaf's codes."""
        if leaf.codes is ALL or len(leaf.codes) < 2 or not self.requestable(leaf):
            return
        codes = list(leaf.codes)
        self.rng.shuffle(codes)
        k = self.rng.randint(1, len(codes) - 1)
        self.add(L.split_explicit(leaf, [codes[:k]] + [[c] for c in codes[k:]]))

    def op_batch(self, leaf):
        """Planning split an explicit leaf into request batches."""
        if leaf.codes is ALL or len(leaf.codes) < 2 or not self.requestable(leaf):
            return
        codes = sorted(leaf.codes)
        cut = self.rng.randint(1, len(codes) - 1)
        kids = L.split_for_batches(leaf, [codes[:cut], codes[cut:]])
        assert len(kids) == 2
        self.add(kids)
        assert L.split_for_batches(kids[0], [kids[0].codes]) == (kids[0],)
        # Only explicit codes are split.
        if leaf.codes is ALL:
            with pytest.raises(ValueError):
                L.split_explicit(leaf, [["001"], ["003"]])

    def op_check(self, leaf):
        """A wildcard leaf's reply, and a check of each place it expects
        that the reply did not show, in one run: more evidence for the same
        leaf, which settles it."""
        if leaf.codes is not ALL or not leaf.expect or not self.requestable(leaf):
            return
        self.run = min(self.run + 1, len(RUNS) - 1)
        places = extent_points(leaf, self.width, self.world)
        returned = set(places)
        omissible = sorted(p for p in returned if p in leaf.expect)
        if omissible and self.rng.random() < 0.7:
            returned.discard(self.rng.choice(omissible))
        primary = self.data_record(leaf, leaf.path, leaf.codes, "answered" if returned else "empty")
        shown = set(returned)
        for a in leaf.expect:
            if a in returned:
                continue
            path = tuple(zip(self.names, a[:-1]))
            state = "answered" if a in self.world else "empty"
            self.data_record(leaf, path, (a[-1],), state, kind="confirm", parent=primary.work.id)
            if state == "answered":
                shown.add(a)
        self.returned[leaf.id] = shown

    def data_record(self, leaf, path, codes, state, kind="data", parent=None):
        wid = self.new_work_id()
        request = Request(endpoint="data", product=ACS5, get=(VARIABLE,), for_=(self.record.level.name, codes),
                          in_=tuple((n, ALL if c is ALL else (c,)) for n, c in path))
        work = Work(id=wid, kind=kind, partitions=(leaf.id,), parent=parent, request=request,
                    expects=Expectation(path=path, codes=codes))
        attempts = (Attempt(n=1, at=0.0, seconds=0.0, outcome="ok" if state == "answered" else "empty"),)
        record = WorkRecord(work=work, state=state, attempts=attempts, run=RUNS[self.run])
        self.work.append(record)
        self.records.append(record)
        return record

    def op_outcome(self, leaf):
        """A request for a requestable leaf in the current run: answered,
        empty, failed or cancelled; a later run's work decides."""
        if not self.requestable(leaf):
            return
        if self.rng.random() < 0.3:
            self.run = min(self.run + 1, len(RUNS) - 1)
        if any(r.run == RUNS[self.run] and r.work.partitions == (leaf.id,) for r in self.work):
            return
        self.returned.pop(leaf.id, None)
        state = self.rng.choice(["reply", "reply", "failed", "cancelled"])
        returned = None
        if state == "reply":
            state, returned = self.reply(leaf)
        wid = self.new_work_id()
        request = Request(endpoint="data", product=ACS5, get=(VARIABLE,), for_=(self.record.level.name, leaf.codes),
                          in_=tuple((n, ALL if c is ALL else (c,)) for n, c in leaf.path))
        work = Work(id=wid, kind="data", partitions=(leaf.id,), request=request,
                    expects=Expectation(path=leaf.path, codes=leaf.codes))
        failure = None
        if state in ("failed", "cancelled"):
            failure = FailureRecord(stage="data", kind="server_error" if state == "failed" else "cancelled", reason="r", work_id=wid)
        attempts = (Attempt(n=1, at=0.0, seconds=0.0, outcome={"answered": "ok", "empty": "empty", "failed": "fatal",
                                                                "cancelled": "cancelled"}[state],
                            kind=None if state in ("answered", "empty") else "server_error"),)
        self.work.append(WorkRecord(work=work, state=state, attempts=attempts, failure=failure, run=RUNS[self.run]))
        if state == "answered":
            self.returned[leaf.id] = returned
        self.records.append(self.work[-1])

    def reply(self, leaf):
        """``(state, places returned)``: the world's places in the leaf's
        pattern, one of them sometimes omitted. Answered when the reply
        shows every code the leaf asks for and every place it expects (a
        place that does not exist cannot be shown: it needs a check);
        empty when it holds nothing, nothing exists there and nothing is
        expected; otherwise not settled (it fails, to be split, checked or
        retried)."""
        places = extent_points(leaf, self.width, self.world)
        returned = set(places)
        # Only a place whose code a clause names can be shown missing: a
        # wildcard reply has no independent list beyond what is named.
        omissible = sorted(p for p in returned if p in self.named_places)
        if omissible and self.rng.random() < 0.5:
            returned.discard(self.rng.choice(omissible))
        if not places and (leaf.codes is not ALL or not leaf.expect):
            return "empty", returned
        if not returned:
            return "failed", returned
        owed = [pad(b, self.width) for b in leaf.bases()] if leaf.codes is not ALL else []
        owed += [pad(a, self.width) for a in leaf.expect]
        if all(any(all(v is ALL or v == x for v, x in zip(o, p)) for p in returned) for o in owed):
            return "answered", returned
        return "failed", returned

    def coverage(self):
        return L.build_coverage(intents_for(self.query), self.partitions, self.records, discoveries=self.discoveries)


def pad_path(p, names):
    have = dict(p.path)
    return [(n, have.get(n, ALL)) for n in names]


# --------------------------------------------------------------------------
# The tests
# --------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["county", "tract"])
def test_random_scopes_and_splits_keep_every_place_at_most_once(level):
    ops: dict = {}
    for case in range(CASES):
        rng = random.Random(SEED * 1000 + case + (0 if level == "county" else 500_000))
        model = Model(rng, level)
        model.check(f"seed {SEED} case {case} after the walk")
        for n in range(rng.randint(3, 12)):
            op = model.step()
            ops[op] = ops.get(op, 0) + 1
            model.check(f"seed {SEED} case {case} step {n} ({op})")
        cov = model.coverage()
        decisions = {pc.id: pc for pc in cov.partitions if pc.is_leaf}
        # A leaf's outcome is its own latest run's work, never a sibling's.
        for leaf in model.leaves():
            own = [r for r in model.work if r.work.partitions == (leaf.id,) and r.work.kind == "data"]
            if own:
                latest = max(own, key=lambda r: RUNS.index(r.run))
                checks = [r for r in model.work if r.work.parent == latest.work.id]
                expected = {"answered": "answered", "empty": "empty"}.get(latest.state, "unresolved")
                if expected == "empty" and any(r.state == "answered" for r in checks):
                    expected = "answered"
                assert decisions[leaf.id].data == expected, (SEED, case, leaf.id)
        owed = any(d.owed for d in cov.discoveries)
        assert cov.complete == (not owed and all(pc.data in ("answered", "empty") for pc in decisions.values()))
    assert all(ops.get(k, 0) > 0 for k in ("missing", "batch", "check", "outcome")), ops


def test_lookups_that_fail_or_find_nothing_are_part_of_the_model():
    failed = empty = 0
    for case in range(2000):
        model = Model(random.Random(SEED + case), "tract")
        failed += sum(r.state == "failed" for r in model.lookups)
        empty += sum(r.state == "empty" for r in model.lookups)
        if failed and empty:
            break
    assert failed and empty


# --------------------------------------------------------------------------
# Mutations: conserved ledgers broken in each way the checker must see
# --------------------------------------------------------------------------


def conserved_models(n=120):
    out = []
    for case in range(n):
        rng = random.Random(SEED * 7 + case)
        model = Model(rng, rng.choice(["county", "tract"]))
        for _ in range(rng.randint(4, 12)):
            model.step()
        out.append(model)
    return out


def problems_of(model, partitions, work=None, discoveries=None):
    owed = obligations(model.query, model.resolution, model.discoveries if discoveries is None else discoveries)
    return obligation_problems(owed, partitions, model.records if work is None else work)


def test_mutations_of_conserved_ledgers_are_all_reported():
    counts = dict.fromkeys(["dropped_expectation", "outside_parent", "cycle", "dropped_leaf", "extra_root", "code_twice",
                            "listing_without_lookup"], 0)
    for model in conserved_models():
        ps = list(model.partitions)
        by_parent: dict = {}
        for p in ps:
            if p.split_from is not None:
                by_parent.setdefault(p.split_from, []).append(p)
        leaves = model.leaves()
        # An expected place dropped from a root or a child.
        for p in ps:
            if p.expect:
                broken = dataclasses.replace(p, expect=p.expect[1:])
                assert problems_of(model, [broken if x is p else x for x in ps]), "dropped expectation"
                counts["dropped_expectation"] += 1
                break
        # A child moved outside its parent.
        for p in ps:
            if p.split_from is not None and p.path and p.path[0][1] is not ALL and p.state == "resolved":
                moved = dataclasses.replace(p, path=(("state", "98"),) + p.path[1:], expect=())
                assert problems_of(model, [moved if x is p else x for x in ps]), "child outside its parent"
                counts["outside_parent"] += 1
                break
        # A cycle in the split graph.
        roots = [p for p in ps if p.split_from is None]
        leaf = next((x for x in leaves if x.split_from is not None), None)
        if leaf is not None:
            root = next(r for r in roots if leaf.id.startswith(r.id))
            looped = dataclasses.replace(root, split_from=leaf.id)
            assert any("cycle" in m for m in problems_of(model, [looped if x is root else x for x in ps]))
            counts["cycle"] += 1
        # A leaf dropped: a root the query owes, or a gap in its parent.
        if leaves:
            gone = leaves[-1]
            assert problems_of(model, [x for x in ps if x is not gone]), "dropped leaf"
            counts["dropped_leaf"] += 1
        # A root the query does not owe.
        if roots:
            extra = dataclasses.replace(roots[0], id="p999999", path=(("state", "98"),) + roots[0].path[1:], expect=())
            assert problems_of(model, ps + [extra]), "extra root"
            counts["extra_root"] += 1
        # One code asked for by two children.
        for parent, kids in by_parent.items():
            if len(kids) > 1 and not any(k.id in by_parent for k in kids):
                twice = dataclasses.replace(kids[1], codes=tuple(sorted(set(kids[1].codes) | {kids[0].codes[0]})),
                                            expect=tuple(a for a in by_id_expect(ps, parent) if a[-1] in set(kids[1].codes) | {kids[0].codes[0]}))
                assert any("overlap" in m for m in problems_of(model, [twice if x is kids[1] else x for x in ps])), "code twice"
                counts["code_twice"] += 1
                break
        # A listing that names no lookup on record.
        named = [d for d in model.discoveries if d.work is not None]
        if named:
            work = [r for r in model.records if r.work.id != named[0].work]
            assert problems_of(model, ps, work), "listing without its lookup"
            counts["listing_without_lookup"] += 1
    assert all(n >= 3 for n in counts.values()), counts


def by_id_expect(partitions, pid):
    return next(p.expect for p in partitions if p.id == pid)


def test_a_target_without_evidence_or_a_cycle_is_refused_when_coverage_is_built():
    from cendat.contracts import Coverage, PartitionCoverage

    model = next(m for m in conserved_models(20) if m.partitions)
    cov = model.coverage()
    two = (cov.intents[0], Intent(id="i0002", target=1, clauses=(0,)))
    with pytest.raises(ValueError, match="target 1 has no root partition and no listing"):
        Coverage(intents=two, partitions=cov.partitions, work=cov.work, discoveries=cov.discoveries)
    root = cov.partitions[0]
    looped = PartitionCoverage(partition=dataclasses.replace(root.partition, split_from=root.id), data="split", geometry="split")
    with pytest.raises(ValueError, match="cycle"):
        Coverage(intents=cov.intents, partitions=(looped,) + cov.partitions[1:], work=cov.work, discoveries=cov.discoveries)
    with pytest.raises(Exception):
        Coverage.from_json({**cov.to_json(), "partitions": [looped.to_json()] + [p.to_json() for p in cov.partitions[1:]]})


def test_two_works_deciding_one_leaf_in_one_run_are_refused():
    from cendat.contracts import Coverage

    for model in conserved_models(40):
        decided = [r for r in model.work if r.state in ("answered", "empty") and r.work.kind == "data"]
        if not decided:
            continue
        r = decided[0]
        twin = dataclasses.replace(r, work=dataclasses.replace(r.work, id=work_id(999_998)))
        cov = model.coverage()
        with pytest.raises(ValueError, match="more than one request deciding"):
            Coverage(intents=cov.intents, partitions=cov.partitions, work=cov.work + (twin,), discoveries=cov.discoveries)
        return
    pytest.fail("no model had an answered leaf")


def test_the_budget_counts_named_places_before_any_lookup():
    asked = []
    clause = Clause(where={"state": [f"{i:02d}" for i in range(40)], "county": [f"{i:03d}" for i in range(300)]})
    with pytest.raises(PlanLimitError):
        walk(LEVELS["county"], [(0, clause)], lambda *a: asked.append(a) or (), budget=10_000)
    assert asked == []
