"""The ledger against an enumerated model of a small geography.

The geography is plain data: three states, two to four counties each, two
or three tracts in each county. Counties may be asked for under a wildcard
state; tracts may be asked for under a wildcard county, but their state must
be listed first (a parent that cannot be a wildcard).

For random scopes (explicit lists, wildcards, overlapping clauses, omitted
parents, codes that do not exist), random lookup failures and empty lookups,
the scope merge builds the roots; then random sequences of splits (missing
codes, carve-outs, batches, refinements after a retried lookup) and
outcomes (answers, failures, cancellations, retries in later runs) change
the ledger. After every step:

* the leaves' extents, enumerated against the geography, equal the
  brute-force answer to the query with each place exactly once;
* the stored ledger equals the computation from the query: what
  :func:`~cendat.contracts.obligations` computes from the query and the
  listings the resolver recorded, checked by
  :func:`~cendat.contracts.obligation_problems` (roots, the patterns the
  clauses name, splits on matched evidence, conservation), before and
  after the coverage and the evidence are saved as JSON and read back;
* a result is complete only when a brute-force count of the world says
  nothing is missing: every place the query asks for that exists is in a
  leaf answered (whose reply holds the world's places in its extent), and
  no leaf settled empty holds a place that exists.

Replies are the world's, but a reply may omit a place whose code a clause
names (omitting any other place of a wildcard is not detectable, and B4
does not claim it): a leaf is answered
only when its reply shows every code it asks for and every place pattern
it asserts (an assertion with a code below a wildcard cannot be shown by
any reply), and empty only when the reply holds nothing and nothing of its
extent exists. So a lost obligation shows as a "complete" result without
a place the world has.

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
    ResolutionListing,
    Target,
    Variables,
    Work,
    WorkRecord,
    check_conservation,
    intents_for,
    merge_scope,
    obligation_problems,
    obligations,
    work_id,
)
from cendat.contracts._json import Reader
from cendat.contracts.obligations import read_resolution
from cendat.contracts.ledger_rules import pad
from cendat.contracts.patterns import is_prefix_pattern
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
    excl = [pad(e, width) for e in partition.excluding]

    def inside(pattern, p):
        return all(v is ALL or v == x for v, x in zip(pattern, p))

    return {p for p in points if any(inside(b, p) for b in bases) and not any(inside(e, p) for e in excl)}


def intended(clauses, level):
    """Each clause spread into one region per combination of its parent
    lists (independent of the merge)."""
    names = LEVELS[level].level.requires
    target = LEVELS[level].level.name
    out = []
    for _, c in clauses:
        w = c.where_map
        lists = [w.get(n, ALL) for n in names]
        for combo in itertools.product(*[v if v is not ALL else (ALL,) for v in lists]):
            out.append((tuple(zip(names, combo)), w.get(target, ALL)))
    return {0: out}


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
        self.listings: list = []
        self.returned: dict = {}  # leaf id -> the places its latest answered reply held
        self.partitions = list(self.resolve())
        self.resolution = Resolution(wildcards=(self.record.wildcard,), unique_rows=(True,), geometry=(False,),
                                     listings=tuple(self.listings))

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

    def lookup_record(self, level, path, partitions, state, found=()):
        wid = self.new_work_id()
        request = Request(endpoint="data", product=ACS5, get=("NAME",), for_=(level, ALL),
                          in_=tuple((n, (c,)) for n, c in path))
        work = Work(id=wid, kind="lookup", partitions=tuple(partitions), request=request, expects=Expectation(path=path))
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
        calls = []

        def lookup(level, path):
            answer = self.answer(level, path)
            calls.append((level, path, answer))
            return answer

        merged = merge_scope(self.record, self.clauses, lookup, budget=10_000)
        for call, (level, path, answer) in zip(merged.lookups, calls):
            state = "failed" if answer is None else "answered" if answer else "empty"
            self.lookups.append(self.lookup_record(level, path, call.partitions or ("p000001",), state, answer or ()))
            self.records.append(self.lookups[-1])
            self.listings.append(ResolutionListing(target=0, level=call.level, path=call.path, outcome=call.outcome,
                                                   found=call.found, work=self.lookups[-1].work.id))
        return merged.partitions

    # -- the ledger ------------------------------------------------------------

    def leaves(self):
        return L.leaves(self.partitions)

    def check(self, where):
        seen = {}
        for leaf in self.leaves():
            for p in extent_points(leaf, self.width, self.points):
                assert p not in seen, f"{where}: {p} is in both {seen[p]} and {leaf.id}"
                seen[p] = leaf.id
        assert set(seen) == self.expected, f"{where}: leaves cover {sorted(set(seen) ^ self.expected)[:5]} wrongly"
        problems = check_conservation(intended(self.clauses, self.level), self.partitions, work=self.records)
        assert problems == (), f"{where}: {problems}"
        # The stored ledger is the computation from the query, before and
        # after it is saved and read back.
        owed = obligations(self.query, self.resolution)
        assert owed.intents == intents_for(self.query)
        problems = obligation_problems(owed, self.partitions, self.records)
        assert problems == (), f"{where}: {problems}"
        cov = self.coverage()
        loaded = Coverage.from_json(json.loads(json.dumps(cov.to_json())))
        r = Reader()
        resolution = r.finish(read_resolution(r, json.loads(json.dumps(self.resolution.to_json())), ()))
        assert loaded == cov and resolution == self.resolution
        assert obligation_problems(obligations(self.query, resolution), loaded.partitions, loaded.work) == (), where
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

    def requestable(self, p):
        if not p.requestable:
            return False
        loose = [n for n, c in pad_path(p, self.names) if c is ALL]
        return not loose or (p.codes is ALL and all(n in self.record.wildcard for n in loose))

    # -- operations -----------------------------------------------------------

    def step(self):
        rng = self.rng
        leaves = list(self.leaves())
        op = rng.choice(["missing", "carve", "batch", "refine", "refine", "carve_twice", "outcome"])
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

    def carvable(self, leaf):
        """Patterns strictly inside a wildcard leaf's extent: an asserted
        one, or one more position named from the geography."""
        if leaf.codes is not ALL or not self.requestable(leaf):
            return []
        whole = leaf.bases()[0]
        k = next(i for i, v in enumerate(whole) if v is ALL)
        prefix = [c for c in whole[:k]]
        out = [a for a in leaf.asserted if a != whole]
        codes = children_of(prefix) if k < len(whole) - 1 else children_of(prefix)
        for code in codes[:3] + MISSING[(self.names + (self.record.level.name,))[k]]:
            out.append(tuple(prefix) + (code,) + (ALL,) * (len(whole) - k - 1))
        excluded = leaf.excluding
        return [q for q in out if not any(all(e_ is ALL or e_ == q_ for e_, q_ in zip(e, q)) for e in excluded)]

    def op_carve(self, leaf):
        """A wildcard reply lacked an asserted code, or a code a later
        check showed missing: carve it out."""
        options = self.carvable(leaf)
        if not options:
            return
        chosen = []
        for q in self.rng.sample(options, k=min(len(options), self.rng.randint(1, 2))):
            if all(any(a is not ALL and b is not ALL and a != b for a, b in zip(q, other)) for other in chosen):
                chosen.append(q)
        self.add(L.split_wildcard(leaf, chosen))

    def op_carve_twice(self, leaf):
        """Carving a code a second time out of a remainder is refused."""
        if not leaf.excluding or leaf.codes is not ALL:
            return
        with pytest.raises(ValueError):
            L.split_wildcard(leaf, [leaf.excluding[0]])

    def op_refine(self, leaf):
        """A retry lists the leaf's first wildcard parent, and refines it if
        the lookup answers."""
        if self.requestable(leaf):
            return
        whole = pad(leaf.bases()[0], self.width)
        k = next((i for i, v in enumerate(whole[:-1]) if v is ALL), None)
        if k is None:
            return
        self.run = min(self.run + 1, len(RUNS) - 1)
        path = tuple((self.names[i], whole[i]) for i in range(k))
        answer = self.answer(self.names[k], path)
        state = "failed" if answer is None else "answered" if answer else "empty"
        record = self.lookup_record(self.names[k], path, (leaf.id,), state, answer or ())
        self.lookups.append(record)
        self.records.append(record)
        if state == "answered":
            kids = L.split_refined(leaf, record)
            self.add(kids)
            # The same refinement with a lookup that is not on record is not accepted.
            fake = dataclasses.replace(record, work=dataclasses.replace(record.work, id=work_id(999_999)))
            forged = [dataclasses.replace(k, found_by=fake.work.id) for k in kids]
            if forged:
                problems = check_conservation(intended(self.clauses, self.level),
                                              [p for p in self.partitions if p not in kids] + forged, work=self.lookups)
                assert any("not among the work records" in m for m in problems)

    def op_outcome(self, leaf):
        """A request for a requestable leaf in the current run: answered,
        empty, failed or cancelled; a later run's work decides."""
        if not self.requestable(leaf):
            return
        if self.rng.random() < 0.3:
            self.run = min(self.run + 1, len(RUNS) - 1)
        if any(r.run == RUNS[self.run] and r.work.partitions == (leaf.id,) for r in self.work):
            return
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
        extent, one of them sometimes omitted. Answered when the reply
        shows every code the leaf asks for and every pattern it asserts
        (one with a code below a wildcard cannot be shown); empty when it
        holds nothing and nothing exists there; otherwise not settled (it
        fails, to be split or retried)."""
        places = extent_points(leaf, self.width, self.world)
        returned = set(places)
        # Only a place whose code a clause names can be shown missing: a
        # wildcard reply has no independent list beyond what is named.
        omissible = sorted(p for p in returned if p in self.named_places)
        if omissible and self.rng.random() < 0.5:
            returned.discard(self.rng.choice(omissible))
        if not places:
            return "empty", returned
        if not returned:
            return "failed", returned
        if any(not is_prefix_pattern(pad(a, self.width)) for a in leaf.asserted):
            return "failed", returned
        owed = [pad(b, self.width) for b in leaf.bases()] if leaf.codes is not ALL else []
        owed += [pad(a, self.width) for a in leaf.asserted]
        if all(any(all(v is ALL or v == x for v, x in zip(o, p)) for p in returned) for o in owed):
            return "answered", returned
        return "failed", returned

    def coverage(self):
        return L.build_coverage(intents_for(self.query), self.partitions, self.records)


def pad_path(p, names):
    have = dict(p.path)
    return [(n, have.get(n, ALL)) for n in names]


# --------------------------------------------------------------------------
# The tests
# --------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["county", "tract"])
def test_random_scopes_and_splits_keep_every_place_exactly_once(level):
    ops: dict = {}
    for case in range(CASES):
        rng = random.Random(SEED * 1000 + case + (0 if level == "county" else 500_000))
        model = Model(rng, level)
        model.check(f"seed {SEED} case {case} after the merge")
        for n in range(rng.randint(3, 12)):
            op = model.step()
            ops[op] = ops.get(op, 0) + 1
            model.check(f"seed {SEED} case {case} step {n} ({op})")
        cov = model.coverage()
        decisions = {pc.id: pc for pc in cov.partitions if pc.is_leaf}
        # A leaf's outcome is its own latest run's work, never a sibling's.
        for leaf in model.leaves():
            own = [r for r in model.work if r.work.partitions == (leaf.id,)]
            if own:
                latest = max(own, key=lambda r: RUNS.index(r.run))
                expected = {"answered": "answered", "empty": "empty"}.get(latest.state, "unresolved")
                assert decisions[leaf.id].data == expected, (SEED, case, leaf.id)
        assert cov.complete == all(pc.data in ("answered", "empty") for pc in decisions.values())
    assert all(ops.get(k, 0) > 0 for k in ("missing", "carve", "batch", "refine", "outcome")), ops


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


def problems_of(model, partitions, work=None):
    return check_conservation(intended(model.clauses, model.level), partitions,
                              work=model.records if work is None else work)


def test_mutations_of_conserved_ledgers_are_all_reported():
    counts = dict.fromkeys(["duplicate_carve", "no_evidence", "dropped_assertion", "outside_parent", "cycle", "dropped_leaf",
                            "dropped_exclusion"], 0)
    for model in conserved_models():
        ps = list(model.partitions)
        by_parent: dict = {}
        for p in ps:
            if p.split_from is not None:
                by_parent.setdefault(p.split_from, []).append(p)
        leaves = model.leaves()
        # A code carved out of a remainder a second time.
        for r in leaves:
            prefix = [e for e in r.excluding if is_prefix_pattern(e)]
            if prefix and r.codes is ALL and r.requestable:
                e = prefix[0]
                dup = dataclasses.replace(r, id=r.id + ".9", split_from=r.id, path=tuple(zip(r.names, e[:-1])),
                                          codes=ALL if e[-1] is ALL else (e[-1],), excluding=(), asserted=())
                rest = dataclasses.replace(r, id=r.id + ".1", split_from=r.id, asserted=())
                assert problems_of(model, ps + [rest, dup]), "duplicate carve-out"
                counts["duplicate_carve"] += 1
                break
        # A refinement whose lookup is not on record.
        for parent, kids in by_parent.items():
            if kids[0].found_by is not None:
                work = [r for r in model.records if r.work.id != kids[0].found_by]
                assert problems_of(model, ps, work), "refinement without evidence"
                counts["no_evidence"] += 1
                break
        # An assertion dropped from a child.
        for p in ps:
            if p.split_from is not None and p.asserted:
                broken = dataclasses.replace(p, asserted=p.asserted[1:])
                assert problems_of(model, [broken if x is p else x for x in ps]), "dropped assertion"
                counts["dropped_assertion"] += 1
                break
        # A child moved outside its parent.
        for p in ps:
            if p.split_from is not None and p.path and p.path[0][1] is not ALL and p.state == "resolved":
                moved = dataclasses.replace(p, path=(("state", "98"),) + p.path[1:], asserted=(), excluding=())
                assert problems_of(model, [moved if x is p else x for x in ps]), "child outside its parent"
                counts["outside_parent"] += 1
                break
        # A cycle in the split graph.
        roots = [p for p in ps if p.split_from is None]
        if leaves and roots:
            leaf = next((x for x in leaves if x.split_from is not None), None)
            if leaf is not None:
                root = next(r for r in roots if leaf.id.startswith(r.id))
                looped = dataclasses.replace(root, split_from=leaf.id)
                assert any("cycle" in m for m in problems_of(model, [looped if x is root else x for x in ps]))
                counts["cycle"] += 1
        # A leaf dropped (one with siblings, or a root): a gap. (Dropping a
        # refinement's only child just leaves the branch unrefined.)
        droppable = [x for x in leaves if x.split_from is None or len(by_parent[x.split_from]) > 1]
        if droppable:
            gone = droppable[-1]
            if extent_points(gone, model.width, model.points):
                assert problems_of(model, [x for x in ps if x is not gone]), "dropped leaf"
                counts["dropped_leaf"] += 1
        # An exclusion dropped from a remainder: an overlap.
        for r in leaves:
            if r.excluding and r.split_from is not None:
                kept = dataclasses.replace(r, excluding=r.excluding[1:])
                assert problems_of(model, [kept if x is r else x for x in ps]), "dropped exclusion"
                counts["dropped_exclusion"] += 1
                break
    assert all(n >= 3 for n in counts.values()), counts


def test_a_missing_root_or_a_cycle_is_refused_when_coverage_is_built():
    from cendat.contracts import Coverage, PartitionCoverage

    model = conserved_models(1)[0]
    cov = model.coverage()
    two = (cov.intents[0], Intent(id="i0002", target=1, clauses=(0,)))
    with pytest.raises(ValueError, match="target 1 has no root partition"):
        Coverage(intents=two, partitions=cov.partitions, work=cov.work)
    root = cov.partitions[0]
    looped = PartitionCoverage(partition=dataclasses.replace(root.partition, split_from=root.id), data="split", geometry="split")
    with pytest.raises(ValueError, match="cycle"):
        Coverage(intents=cov.intents, partitions=(looped,) + cov.partitions[1:], work=cov.work)
    with pytest.raises(Exception):
        Coverage.from_json({**cov.to_json(), "partitions": [looped.to_json()] + [p.to_json() for p in cov.partitions[1:]]})


def test_two_works_deciding_one_leaf_in_one_run_are_refused():
    from cendat.contracts import Coverage

    for model in conserved_models(40):
        decided = [r for r in model.work if r.state in ("answered", "empty")]
        if not decided:
            continue
        r = decided[0]
        twin = dataclasses.replace(r, work=dataclasses.replace(r.work, id=work_id(999_998)))
        cov = model.coverage()
        with pytest.raises(ValueError, match="more than one request deciding"):
            Coverage(intents=cov.intents, partitions=cov.partitions, work=cov.work + (twin,))
        return
    pytest.fail("no model had an answered leaf")


def test_the_budget_counts_assertions_before_any_lookup():
    asked = []
    clause = Clause(where={"state": [f"{i:02d}" for i in range(40)], "county": [f"{i:03d}" for i in range(300)]})
    with pytest.raises(PlanLimitError):
        merge_scope(LEVELS["county"], [(0, clause)], lambda *a: asked.append(a) or (), budget=10_000)
    assert asked == []
