"""Driving the walk of a scope over the generated worlds of the scope
oracles, and comparing what it builds with them.

The worlds, the clauses and the two oracles are those of
``tests/unit/engine`` (:mod:`engine.scope_worlds`, :mod:`engine.scope_oracles`):
a world is a small explicit tree of places; oracle A says which places a
scope means and oracle B which named places it obliges a client to
confirm. Nothing here decides what a clause means with the code under
test: it only builds the walk's inputs from a world and reads its records.

A listing is answered from the tree, except where ``faults`` (keyed by the
level listed and the codes of its parents, outermost first) say it fails
(``"fail"``), answers that there is nothing (``"empty"``) or leaves out the
codes of a tuple (a short listing).
"""

from __future__ import annotations

import json
import random
from typing import Any, Callable, Optional, Sequence

from cendat.contracts import ALL, Clause, LevelRef, ScopeWalk, walk
from cendat.contracts.records import LevelRecord

from engine import scope_oracles as O
from engine import scope_worlds as W

from .contracts_helpers import ACS5

#: Budget large enough that no generated world reaches it.
BIG = 10**7
#: The patterns of listings the sweep runs, each over its own worlds.
PATTERNS = ("truthful", "failed", "short_named", "short_unnamed", "none", "mixed")


def level_record(tree: O.Tree, wildcards: Sequence[str] = ()) -> LevelRecord:
    level = LevelRef(name=tree.levels[-1], sumlev=None, requires=tree.levels[:-1])
    return LevelRecord(product=ACS5, level=level, wildcard=tuple(w for w in tree.levels[:-1] if w in set(wildcards)))


def clause_of(raw: dict, reverse: bool = False) -> Clause:
    """A scope clause from an oracle clause (codes written in reverse order
    when ``reverse``)."""
    where = []
    for name, codes in raw.items():
        if isinstance(codes, str):
            where.append((name, codes))
        else:
            codes = list(codes)
            where.append((name, codes[::-1] if reverse else codes))
    return Clause(where=tuple(where))


class Lookup:
    """A lookup answered from ``tree`` with ``faults``; it records every
    call."""

    def __init__(self, tree: O.Tree, faults: Optional[dict] = None) -> None:
        self.tree = tree
        self.faults = dict(faults or {})
        self.calls: list = []

    def answer(self, level: str, parents: tuple) -> Any:
        """What the listing of ``level`` under ``parents`` answers: codes, or
        None when it fails."""
        kids = set(self.tree.children(parents))
        fault = self.faults.get((level, parents))
        if fault == "fail":
            return None
        if fault == "empty":
            return ()
        if isinstance(fault, tuple):
            kids -= set(fault)
        return tuple(sorted(kids))

    def __call__(self, level: str, path: tuple) -> Any:
        parents = tuple(code for _, code in path)
        self.calls.append((level, parents))
        return self.answer(level, parents)


def run_walk(tree: O.Tree, clauses: Sequence[dict], wildcards: Sequence[str] = (), faults: Optional[dict] = None, *,
             budget: int = BIG, reverse: bool = False) -> tuple:
    """``(walk, lookup)`` for a world, its clauses and the faults of its
    listings."""
    lookup = Lookup(tree, faults)
    out = walk(level_record(tree, wildcards), [(i, clause_of(c, reverse)) for i, c in enumerate(clauses)], lookup,
               budget=budget)
    return out, lookup


def keys_asked(w: ScopeWalk) -> list:
    """The listings a walk made, as ``(level, parent codes)``."""
    return [(d.listed, d.prefix) for d in w.discoveries]


def canonical(w: ScopeWalk, clauses: Sequence[dict]) -> str:
    """The walk's serialised form with each clause index replaced by the
    clause it names (so that the order and repetition of the clauses can be
    compared)."""
    doc = w.to_json()

    def named(indexes: list) -> list:
        return sorted({json.dumps(O.normalize_clause(w.parents + (w.level,), clauses[i]), sort_keys=True) for i in indexes})

    for x in doc["leaves"] + doc["discoveries"]:
        x["clauses"] = named(x["clauses"])
    return json.dumps(doc, sort_keys=True)


# --------------------------------------------------------------------------
# The comparison with the oracles
# --------------------------------------------------------------------------


def stop_depth(tree: O.Tree, clauses: Sequence[dict], wildcards: Sequence[str], address: tuple) -> Optional[int]:
    """The shortest prefix of ``address`` (a place or a parent path) below
    which one request may ask for everything: every parent from there on
    may be a wildcard, and a clause whose restrictions match the prefix
    names no level from there on. None when there is none above the
    target."""
    levels = tree.levels
    m = len(levels) - 1
    for k in range(min(len(address), m) + 1):
        if k == m or not all(n in wildcards for n in levels[k:m]):
            continue
        for raw in clauses:
            c = O.normalize_clause(levels, raw)
            if all(n in levels[:k] and address[levels.index(n)] in codes for n, codes in c.items()):
                return k
    return None


def discoverable(tree: O.Tree, clauses: Sequence[dict], lookup: Lookup, address: tuple, upto: Optional[int] = None) -> Optional[int]:
    """None when every code of ``address`` above position ``upto`` (the
    target, by default) is named there by a clause that applies or is among
    what the listing there answers (whether or not the walk asked for it);
    else the first position where neither holds."""
    for i, level in enumerate(tree.levels[:-1] if upto is None else tree.levels[:upto]):
        parents = address[:i]
        if address[i] in W.named_here(tree, list(clauses), level, parents):
            continue
        answer = lookup.answer(level, parents)
        if answer is not None and address[i] in answer:
            continue
        return i
    return None


def excused(tree: O.Tree, clauses: Sequence[dict], w: ScopeWalk, e: tuple) -> bool:
    """Whether an expectation ``e`` that oracle B does not owe is one the
    walk owes under a named child its listing did not find: there is ONE
    clause that names a code at the target level and matches ``e`` all the
    way down (at every level ``e``'s code is the clause's code there, or
    the clause leaves that level open), and at every level ``j`` where that
    clause leaves the level open and the listing under ``e[:j]`` does not
    hold ``e[j]`` (or there is no listing there), some clause active at
    exactly the prefix ``e[:j]`` names ``e[j]``. Nothing else is excused."""
    levels = tree.levels
    normal = [O.normalize_clause(levels, raw) for raw in clauses]
    listed = {(d.listed, d.prefix): d for d in w.discoveries}

    def active_names(j: int) -> bool:
        return any(levels[j] in c and e[j] in c[levels[j]]
                   and all(n not in c or e[i] in c[n] for i, n in enumerate(levels[:j])) for c in normal)

    for c in normal:
        if e[-1] not in c.get(levels[-1], ()):
            continue
        if any(n in c and e[j] not in c[n] for j, n in enumerate(levels[:-1])):
            continue
        ok = True
        for j, n in enumerate(levels[:-1]):
            if n in c:
                continue
            d = listed.get((n, e[:j]))
            if (d is None or e[j] not in d.found) and not active_names(j):
                ok = False
                break
        if ok:
            return True
    return False


def check_world(tree: O.Tree, clauses: Sequence[dict], wildcards: Sequence[str] = (), faults: Optional[dict] = None, *,
                walker: Optional[Callable] = None) -> list:
    """Every way the walk of this world disagrees with the oracles, as text;
    empty when it agrees. ``walker`` stands in for :func:`run_walk` (to
    show the comparison rejects a wrong walk)."""
    w, lookup = (walker or run_walk)(tree, clauses, wildcards, faults)
    faults = lookup.faults
    problems: list = []
    # Each listing asked once, and each one recorded.
    if len(set(lookup.calls)) != len(lookup.calls):
        problems.append(f"a listing was asked twice: {lookup.calls}")
    if sorted(lookup.calls) != sorted(keys_asked(w)):
        problems.append(f"the listings asked {sorted(lookup.calls)} are not those recorded {sorted(keys_asked(w))}")
    for d in w.discoveries:
        fault = faults.get((d.listed, d.prefix))
        want = {"fail": "failed", "empty": "empty"}.get(fault) if isinstance(fault, str) else None
        if want is None:
            answer = lookup.answer(d.listed, d.prefix)
            want = "found" if answer else "empty"
        if d.outcome != want:
            problems.append(f"the listing of {d.listed} under {d.prefix} is recorded {d.outcome}, answered {want}")
    # No two leaves can ask for one place.
    for a in w.leaves:
        for b in w.leaves:
            if a is not b and len(b.prefix) <= len(a.prefix) and a.prefix[:len(b.prefix)] == b.prefix:
                problems.append(f"leaves {a.prefix} and {b.prefix} overlap")
    # What each listing serves: the leaves below it, or, at or below a
    # prefix where one request may ask for everything, expectations only.
    for d in w.discoveries:
        want = "children" if stop_depth(tree, clauses, wildcards, d.prefix) is None else "expectations"
        if d.serves != want:
            problems.append(f"the listing of {d.listed} under {d.prefix} serves {d.serves}, not {want}")
    # Oracle A, restricted to what the listings above a request for
    # everything let be discovered: below such a prefix nothing is lost.
    held: dict = {}
    for p in tree.places:
        n = sum(1 for x in w.leaves if x.holds(p))
        if n > 1:
            problems.append(f"place {p} is asked for by {n} leaves")
        if n:
            held[p] = n
    wanted = {p for p in O.places_in_scope(tree, list(clauses))
              if discoverable(tree, clauses, lookup, p, stop_depth(tree, clauses, wildcards, p)) is None}
    if set(held) != wanted:
        missing, extra = sorted(wanted - set(held)), sorted(set(held) - wanted)
        problems.append(f"the leaves hold {len(held)} places; oracle A, as discoverable, {len(wanted)}: "
                        f"missing {missing}, extra {extra}")
    # Oracle B: each obligation an expectation of exactly one leaf, or under
    # an owed listing (or hidden by a listing that left it out).
    expectations = list(w.expectations())
    if len(set(expectations)) != len(expectations):
        problems.append("a named place is an expectation of two leaves")
    have = set(expectations)
    obligations = O.named_obligations(tree, list(clauses))
    # An expectation oracle B does not owe is excused only where the walk
    # owes a check under a named child its listing did not find
    # (:func:`excused`): the service settles it.
    for e in sorted(have - obligations):
        if not excused(tree, clauses, w, e):
            problems.append(f"expectation {e}, which oracle B does not owe, is not owed under a named child its listing did not find")
    for o in sorted(obligations - have):
        # Every clause that owes it must have lost it to a listing that did
        # not show a parent the clause left open: a failed one, which stays
        # owed, or one that left the parent out.
        for raw in clauses:
            c = O.normalize_clause(tree.levels, raw)
            if o not in O.named_obligations(tree, [raw]):
                continue
            i = next((j for j, level in enumerate(tree.levels[:-1])
                      if level not in c and o[j] not in (lookup.answer(level, o[:j]) or ())), None)
            if i is None:
                problems.append(f"named place {o} is no leaf's expectation")
                continue
            key = (tree.levels[i], o[:i])
            fault = faults.get(key)
            record = next((d for d in w.discoveries if (d.listed, d.prefix) == key), None)
            if fault == "fail":
                if record is None or not record.owed or not record.under(o):
                    problems.append(f"named place {o} lies under the failed listing {key}, which is not owed")
            elif fault == "empty" or isinstance(fault, tuple):
                # A listing that left the parent out hid the named place: it
                # is no expectation and lies under no owed listing. No walk
                # can know it; a reply that shows the parent contradicts the
                # listing, and the engine's contradiction check owns that.
                # (Where another listing on its path failed as well, that
                # one may leave it owed.)
                if record is None or record.owed:
                    problems.append(f"named place {o} was hidden by the listing {key}, which the walk did not record")
                if "fail" not in faults.values() and any(d.owed and d.under(o) for d in w.discoveries):
                    problems.append(f"named place {o}, hidden by the listing {key}, is under an owed listing")
            else:
                problems.append(f"named place {o} is lost though nothing failed at {key}")
    # Truthful listings: every obligation of oracle B is an expectation.
    if not faults and not obligations <= have:
        problems.append(f"with truthful listings oracle B owes what no leaf expects: {sorted(obligations - have)}")
    # The places a leaf holds are each held by the one leaf leaf_for gives.
    for p in held:
        if not w.leaf_for(p) or not w.leaf_for(p).holds(p):
            problems.append(f"leaf_for does not find the leaf of {p}")
    # The records read back as they were written.
    if ScopeWalk.from_json(json.dumps(w.to_json())) != w:
        problems.append("the walk does not read back as written")
    return problems


# --------------------------------------------------------------------------
# Generated worlds and their listings
# --------------------------------------------------------------------------


def pick_faults(spec: W.Spec, rng: random.Random, pattern: str) -> dict:
    """Faults of ``pattern`` on listings the healthy walk of ``spec``
    makes."""
    if pattern == "truthful":
        return {}
    healthy, _ = run_walk(spec.tree, spec.clauses, spec.wildcards)
    keys = keys_asked(healthy)
    if not keys:
        return {}
    tree = spec.tree
    out: dict = {}
    if pattern in ("failed", "mixed"):
        for k in rng.sample(keys, rng.randint(1, min(3, len(keys)))):
            out[k] = "fail"
    if pattern in ("none", "mixed"):
        for k in rng.sample(keys, rng.randint(1, min(2, len(keys)))):
            out.setdefault(k, "empty")
    for kind in ("short_named", "short_unnamed"):
        if pattern not in (kind, "mixed"):
            continue
        options = []
        for level, parents in keys:
            kids = set(tree.children(parents))
            named = W.named_here(tree, spec.clauses, level, parents) & kids
            pool = named if kind == "short_named" else kids - named
            if pool:
                options.append(((level, parents), sorted(pool)))
        if options:
            for k, pool in rng.sample(options, rng.randint(1, min(2, len(options)))):
                out.setdefault(k, tuple(rng.sample(pool, rng.randint(1, len(pool)))))
    return out


def make(seed: int, pattern: str, n: int) -> tuple:
    """World ``n`` of ``pattern``: ``(spec, faults)``."""
    rng = W.rng_for(seed, "walk-" + pattern, n)
    spec = W.gen_spec(rng)
    return spec, pick_faults(spec, rng, pattern)


def describe(spec: W.Spec, faults: dict) -> str:
    return O.describe(spec.tree, spec.clauses, f"wildcards={list(spec.wildcards)} listings={dict(sorted(faults.items()))}")


def shrink(spec: W.Spec, faults: dict, rounds: int = 200) -> tuple:
    """A smaller world that still disagrees, by greedy one-step reductions
    (bounded by ``rounds``)."""

    def fails(s: W.Spec, f: dict) -> bool:
        try:
            return bool(check_world(s.tree, s.clauses, s.wildcards, f))
        except Exception:  # noqa: BLE001 - an error is a disagreement too
            return True

    for _ in range(rounds):
        for s in W._smaller(W.Spec(spec.tree, spec.clauses, spec.wildcards)):
            if fails(s, faults):
                spec = s
                break
        else:
            for k in sorted(faults):
                f = {a: b for a, b in faults.items() if a != k}
                if fails(spec, f):
                    faults = f
                    break
            else:
                return spec, faults
    return spec, faults


def sweep(pattern: str, count: int, seed: int = 0) -> tuple:
    """Run ``count`` worlds of ``pattern``: ``(worlds, faulted listings,
    owed listings, places held, disagreements, leaves)``, the disagreements as
    ``(n, description of the smallest failing world, problems)``."""
    bad = []
    faulted = owed = places = leaves = 0
    for n in range(count):
        spec, faults = make(seed, pattern, n)
        faulted += len(faults)
        try:
            problems = check_world(spec.tree, spec.clauses, spec.wildcards, faults)
        except Exception as exc:  # noqa: BLE001 - reported with the world
            problems = [f"raised {type(exc).__name__}: {exc}"]
        if problems:
            small, f = shrink(spec, faults)
            bad.append((n, describe(small, f), problems[:3]))
            continue
        w, _ = run_walk(spec.tree, spec.clauses, spec.wildcards, faults)
        owed += len(w.owed())
        leaves += len(w.leaves)
        places += sum(1 for p in spec.tree.places if w.leaf_for(p) is not None)
    return count, faulted, owed, places, bad, leaves
