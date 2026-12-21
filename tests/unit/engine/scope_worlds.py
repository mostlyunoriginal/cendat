"""Generated worlds and scopes, and the properties checked over them.

Every case is made from its own seeded generator (``random.Random`` of the
text ``"<seed>:<property>:<number>"``), so case ``n`` of a property is the
same however many cases are run. Worlds are small and irregular: three to
seven levels (deeper ones rarely), parents with different numbers of
children, the same code under different parents, parents with no children;
one to nine clauses naming codes that exist and a code that does not
(``ABSENT``); a random set of parent levels the target may leave a wildcard.

Each ``check_*`` function runs one case and returns ``(problems, summary)``:
no problems means today's engine got the case right. The fault models are
kept apart, one function each:

1. :func:`check_failed_listings`: truthful replies; some listings fail.
2. :func:`check_short_named_listings`: listings that leave out children a
   clause names there (so the omission is detectable: the walk visits a
   named child whatever the listing says), every data reply truthful.
   :func:`check_contradiction`: listings short or empty at random; only what
   any client can know is demanded (a place a data reply showed is not
   missing from a complete result).
3. :func:`check_dropped_from_wildcards`: truthful listings; data replies to
   target-wildcard requests leave places out. A place that no clause names
   cannot be known missing by any client; only named places are demanded.

A listing that falsely says "nothing here", with nothing later to
contradict it, cannot be detected by any client: no check demands it.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from typing import Optional

from cendat.engine import RunSettings

from . import scope_drive as D
from . import scope_oracles as O

CODES = ("01", "02", "03")
#: A code that no world has.
ABSENT = "09"
MAX_PLACES = 40


@dataclass
class Spec:
    """One generated case: a world, clauses, the wildcard parents, and the
    faults of its first run."""

    tree: O.Tree
    clauses: list
    wildcards: tuple = ()
    faults: D.Faults = field(default_factory=D.Faults)

    def case(self, clauses: Optional[list] = None) -> D.TreeCase:
        return D.TreeCase(self.tree, self.clauses if clauses is None else clauses, wildcards=self.wildcards)

    def describe(self) -> str:
        return O.describe(self.tree, self.clauses, f"wildcards={list(self.wildcards)} faults: {self.faults.describe()}")


def rng_for(seed: int, prop: str, n: int) -> random.Random:
    return random.Random(f"{seed}:{prop}:{n}")


def gen_tree(rng: random.Random) -> O.Tree:
    while True:
        depth = rng.choices([3, 4, 5, 6, 7], [40, 30, 18, 7, 5])[0]
        levels = D.LEVEL_NAMES[:depth]
        wide = depth <= 4
        places: list = []
        extra: list = []

        def grow(prefix: tuple) -> None:
            k = len(prefix)
            if k == depth:
                places.append(prefix)
                return
            if k == 0:
                n = rng.randint(1, 3 if wide else 2)
            else:
                n = rng.choices([0, 1, 2, 3], [15, 45, 30, 10 if wide else 0])[0]
            if n == 0:
                extra.append(prefix)
            for c in sorted(rng.sample(CODES, n)):
                grow(prefix + (c,))

        grow(())
        if 0 < len(places) <= MAX_PLACES:
            return O.Tree(levels, places, extra)


def gen_clause(rng: random.Random, levels: tuple) -> dict:
    out = {}
    for name in levels:
        if rng.random() < 0.6:
            continue
        pool = list(CODES) + ([ABSENT] if rng.random() < 0.15 else [])
        out[name] = tuple(sorted(rng.sample(pool, rng.choice([1, 1, 2]))))
    return out


def gen_spec(rng: random.Random) -> Spec:
    tree = gen_tree(rng)
    n = rng.choices([1, 2, 3, 4, 5, 9], [20, 30, 25, 12, 8, 5])[0]
    clauses = [gen_clause(rng, tree.levels) for _ in range(n)]
    wildcards = tuple(x for x in tree.levels[:-1] if rng.random() < 0.3)
    return Spec(tree, clauses, wildcards)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def listings_sent(case: D.TreeCase, phase: str) -> list:
    """The listings a run sent, as ``(level, parent codes)``, in order,
    each once."""
    levels = case.tree.levels
    out: list = []
    for s in case.trace:
        if s.phase != phase or s.kind != "lookup":
            continue
        given = dict(s.within)
        key = (s.level, tuple(given[n][0] for n in levels[:levels.index(s.level)]))
        if key not in out:
            out.append(key)
    return out


def named_here(tree: O.Tree, clauses: list, level: str, parents: tuple) -> set:
    """The codes of ``level`` under ``parents`` that a clause names there
    while its restrictions above match ``parents`` (plain Python)."""
    k = tree.levels.index(level)
    out: set = set()
    for raw in clauses:
        c = O.normalize_clause(tree.levels, raw)
        if level not in c:
            continue
        if all(parents[i] in c[n] for i, n in enumerate(tree.levels[:k]) if n in c):
            out |= set(c[level])
    return out


#: The spec, case and outcome of the last run made by a check, for
#: :func:`classify` (each check's last run is the one its problems are about).
LAST: dict = {}


def healthy(spec: Spec, clauses: Optional[list] = None) -> tuple:
    """A run with nothing wrong: ``(case, outcome)``."""
    case = spec.case(clauses)
    out = D.run_case(case, D.Faults(), retries=0, fresh=False)
    LAST.update(spec=spec, case=case, out=out)
    return case, out


SETTINGS = RunSettings(retries=0, max_workers=4)


# --------------------------------------------------------------------------
# Properties
# --------------------------------------------------------------------------


def check_healthy(spec: Spec) -> tuple:
    """With truthful replies and no failures the result is complete and
    holds exactly oracle A's places."""
    case, out = healthy(spec)
    v = D.compare(case, out.first, phases=("first",), error=out.errors.get("first"))
    problems = list(v.rows) + ([] if v.complete else ["not complete with nothing wrong"])
    return problems, v.summary(len(O.places_in_scope(spec.tree, spec.clauses)))


def check_healthy_named(spec: Spec) -> tuple:
    """With truthful replies and no failures every named code of oracle B
    has a row or an answer for exactly that place."""
    case, out = healthy(spec)
    v = D.compare(case, out.first, phases=("first",), error=out.errors.get("first"))
    problems = [p for p in v.problems if p not in v.rows] if v.complete else ["not complete with nothing wrong"]
    return problems, v.summary(len(O.places_in_scope(spec.tree, spec.clauses))) + f", {len(v.unmet)} named codes unmet"


def reordered(rng: random.Random, clauses: list) -> list:
    """The clauses shuffled, with one of them repeated."""
    out = list(clauses) + [rng.choice(clauses)]
    rng.shuffle(out)
    return out


def check_reorder(spec: Spec, rng: random.Random) -> tuple:
    """Reordering the clauses, or repeating one, changes neither the places
    nor the named-code obligations: oracle against oracle, and the engine
    (healthy) against the oracle."""
    other = reordered(rng, spec.clauses)
    problems = []
    if O.places_in_scope(spec.tree, other) != O.places_in_scope(spec.tree, spec.clauses):
        problems.append("oracle A changed with the order of the clauses")
    if O.named_obligations(spec.tree, other) != O.named_obligations(spec.tree, spec.clauses):
        problems.append("oracle B changed with the order of the clauses")
    case0, out0 = healthy(spec)
    v0 = D.compare(case0, out0.first, phases=("first",), error=out0.errors.get("first"))
    case, out = healthy(spec, other)
    v = D.compare(case, out.first, phases=("first",), error=out.errors.get("first"))
    problems += [f"reordered: {p}" for p in v.rows] + ([] if v.complete else ["reordered: not complete"])
    if v.unmet != v0.unmet:
        problems.append(f"reordered: the engine leaves named codes unmet {v.unmet}, in the given order {v0.unmet}")
    return problems, f"reordered {other}: {v.summary(len(O.places_in_scope(spec.tree, spec.clauses)))}"


def check_monotone(spec: Spec, rng: random.Random) -> tuple:
    """Adding a clause never removes a place from the result (engine, with
    nothing wrong) or from the oracle."""
    extra = gen_clause(rng, spec.tree.levels)
    more = list(spec.clauses) + [extra]
    problems = []
    if not O.places_in_scope(spec.tree, spec.clauses) <= O.places_in_scope(spec.tree, more):
        problems.append("oracle A lost a place when a clause was added")
    _, a = healthy(spec)
    _, b = healthy(spec, more)
    if a.first is None or b.first is None:
        return [f"a run raised: {a.errors or b.errors}"], ""
    pa = set(D.result_places(a.first, spec.tree.levels))
    pb = set(D.result_places(b.first, spec.tree.levels))
    lost = sorted(pa - pb)
    if lost:
        problems.append(f"adding {extra} removed {lost} from the result")
    return problems, f"{len(pa)} places, then {len(pb)} with {extra}"


def _with_faults(spec: Spec, faults: D.Faults) -> Spec:
    return Spec(spec.tree, spec.clauses, spec.wildcards, faults)


def _run(spec: Spec, faults: D.Faults) -> tuple:
    case = spec.case()
    out = D.run_case(case, faults, retries=2, settings=SETTINGS, fresh=True)
    LAST.update(spec=spec, case=case, out=out)
    return case, out


def pick_failed_listings(spec: Spec, rng: random.Random) -> D.Faults:
    case, _ = healthy(spec)
    keys = listings_sent(case, "first")
    if not keys:
        return D.Faults()
    chosen = rng.sample(keys, rng.randint(1, min(3, len(keys))))
    return D.Faults(listings={k: "fail" for k in chosen})


def check_failed_listings(spec: Spec) -> tuple:
    """Fault model 1: truthful replies, some listings fail. The first run
    is a correct (possibly incomplete) answer; a healthy retry ends complete
    and equal to a fresh healthy run; a second retry sends nothing."""
    _, out = _run(spec, spec.faults)
    return D.convergence(out, named=False)


def pick_short_named_listings(spec: Spec, rng: random.Random) -> D.Faults:
    case, _ = healthy(spec)
    options = []
    for level, parents in listings_sent(case, "first"):
        named = named_here(spec.tree, spec.clauses, level, parents) & set(spec.tree.children(parents))
        if named:
            options.append(((level, parents), sorted(named)))
    if not options:
        return D.Faults()
    chosen = rng.sample(options, rng.randint(1, min(2, len(options))))
    return D.Faults(listings={k: tuple(rng.sample(named, rng.randint(1, len(named)))) for k, named in chosen})


def check_short_named_listings(spec: Spec) -> tuple:
    """Fault model 2, detectable: listings leave out children a clause names
    there. Same demands as model 1."""
    _, out = _run(spec, spec.faults)
    return D.convergence(out, named=False)


def pick_any_short_listings(spec: Spec, rng: random.Random) -> D.Faults:
    case, _ = healthy(spec)
    keys = listings_sent(case, "first")
    if not keys:
        return D.Faults()
    out = {}
    for k in rng.sample(keys, rng.randint(1, min(2, len(keys)))):
        kids = list(spec.tree.children(k[1]))
        out[k] = "empty" if not kids or rng.random() < 0.3 else tuple(rng.sample(kids, rng.randint(1, len(kids))))
    return D.Faults(listings=out)


def check_contradiction(spec: Spec) -> tuple:
    """Fault model 2, in general: listings short or empty at random. Only
    what a client can know is demanded: no place twice or outside the
    scope, no internal error, and a complete result lacks no place of the
    scope that a data reply of its own runs showed (a contradiction is
    never complete)."""
    case, out = _run(spec, spec.faults)
    expected = O.places_in_scope(spec.tree, spec.clauses)
    problems = [f"{k} raised {type(e).__name__}: {e}" for k, e in out.errors.items()]
    results = [("first", out.first, 0)] + [(f"retry{i + 1}", r, i + 1) for i, r in enumerate(out.retries)]
    parts = []
    for name, r, n in results:
        if r is None:
            continue
        phases = D.phases_of(out, n)
        v = D.compare(case, r, phases=phases, tolerate_missing=expected)
        parts.append(f"{name} {v.summary(len(expected))}")
        problems += [f"{name}: {p}" for p in v.rows]
        if r.complete:
            shown = (case.shown(phases) & expected) - set(v.places)
            if shown:
                problems.append(f"{name}: complete, yet data replies showed {sorted(shown)}, which it lacks")
    return problems, "; ".join(parts) + f"; oracle {len(expected)}"


def pick_dropped(spec: Spec, rng: random.Random) -> D.Faults:
    expected = sorted(O.places_in_scope(spec.tree, spec.clauses))
    if not expected:
        return D.Faults()
    return D.Faults(drop=frozenset(rng.sample(expected, rng.randint(1, min(2, len(expected))))))


def check_dropped_from_wildcards(spec: Spec) -> tuple:
    """Fault model 3: data replies to target-wildcard requests leave places
    out, listings truthful. A dropped place that no clause names cannot be
    known missing and is excused; a named one must be confirmed. When the
    first run says incomplete, a healthy retry ends at the fresh answer."""
    _, out = _run(spec, spec.faults)
    named = O.named_obligations(spec.tree, spec.clauses)
    return D.convergence(out, first_tolerate=frozenset(spec.faults.drop - named), require_retry=False, named=False)


def pick_mixed(spec: Spec, rng: random.Random) -> D.Faults:
    a = pick_failed_listings(spec, rng)
    b = pick_short_named_listings(spec, rng)
    c = pick_dropped(spec, rng)
    listings = dict(b.listings)
    listings.update(a.listings)
    return D.Faults(listings=listings, drop=c.drop)


def check_named_never_complete_unmet(spec: Spec) -> tuple:
    """A result never says complete while a named-code obligation is unmet
    (failed listings, short listings of named children and wildcard replies
    leaving places out, together)."""
    case, out = _run(spec, spec.faults)
    problems = [f"{k} raised {type(e).__name__}: {e}" for k, e in out.errors.items()]
    obligations = O.named_obligations(spec.tree, spec.clauses)
    parts = []
    for i, r in enumerate([out.first] + out.retries):
        if r is None or not r.complete:
            continue
        held = D.result_places(r, spec.tree.levels)
        unmet = O.unmet_obligations(obligations, rows=held, answered_none=case.answered_none(D.phases_of(out, i), obligations),
                                    complete=True, owed=lambda a: False)
        name = "first" if i == 0 else f"retry{i}"
        parts.append(f"{name} complete with {len(set(held))} places")
        if unmet:
            problems.append(f"{name}: complete with named codes unmet: {unmet}")
    return problems, "; ".join(parts) + f"; {len(obligations)} named obligations"


#: property name -> (how its faults are picked, or None; its check)
PROPERTIES = {
    "healthy": (None, check_healthy),
    "healthy_named": (None, check_healthy_named),
    "reorder": ("rng", check_reorder),
    "monotone": ("rng", check_monotone),
    "failed_listings": (pick_failed_listings, check_failed_listings),
    "short_named_listings": (pick_short_named_listings, check_short_named_listings),
    "contradiction": (pick_any_short_listings, check_contradiction),
    "dropped_from_wildcards": (pick_dropped, check_dropped_from_wildcards),
    "named_never_complete_unmet": (pick_mixed, check_named_never_complete_unmet),
}


def make(seed: int, prop: str, n: int) -> tuple:
    """Case ``n`` of property ``prop``: ``(spec, rng)``, the spec carrying its
    faults."""
    rng = rng_for(seed, prop, n)
    spec = gen_spec(rng)
    picker, _ = PROPERTIES[prop]
    if callable(picker):
        spec = _with_faults(spec, picker(spec, rng))
    return spec, rng


def check(prop: str, spec: Spec, rng: Optional[random.Random] = None) -> tuple:
    """Run property ``prop`` on ``spec``: ``(problems, summary)``."""
    picker, fn = PROPERTIES[prop]
    if picker == "rng":
        return fn(spec, rng or random.Random(0))
    return fn(spec)


def run_case_number(seed: int, prop: str, n: int) -> tuple:
    spec, rng = make(seed, prop, n)
    problems, summary = check(prop, spec, rng)
    return spec, problems, summary


# --------------------------------------------------------------------------
# Shrinking
# --------------------------------------------------------------------------


def _tree_without(tree: O.Tree, place: Optional[tuple] = None, node: Optional[tuple] = None) -> O.Tree:
    """The tree less one place, or less one childless parent."""
    return O.Tree(tree.levels, [p for p in tree.places if p != place], [n for n in tree.extra if n != node])


def _smaller(spec: Spec):
    """Candidate specs one step smaller than ``spec``."""
    t = spec.tree
    for i in range(len(spec.clauses)):
        if len(spec.clauses) > 1:
            yield Spec(t, spec.clauses[:i] + spec.clauses[i + 1:], spec.wildcards, spec.faults)
    for p in sorted(t.places):
        if len(t.places) > 1:
            yield Spec(_tree_without(t, place=p), spec.clauses, spec.wildcards, spec.faults)
    for n in t.extra:
        yield Spec(_tree_without(t, node=n), spec.clauses, spec.wildcards, spec.faults)
    for i, c in enumerate(spec.clauses):
        for name, codes in c.items():
            if len(codes) > 1:
                for code in codes:
                    smaller = dict(c)
                    smaller[name] = tuple(x for x in codes if x != code)
                    yield Spec(t, spec.clauses[:i] + [smaller] + spec.clauses[i + 1:], spec.wildcards, spec.faults)
    for w in spec.wildcards:
        yield Spec(t, spec.clauses, tuple(x for x in spec.wildcards if x != w), spec.faults)
    f = spec.faults
    for k in sorted(f.listings):
        rest = {a: b for a, b in f.listings.items() if a != k}
        yield Spec(t, spec.clauses, spec.wildcards, D.Faults(listings=rest, drop=f.drop))
    for p in sorted(f.drop):
        yield Spec(t, spec.clauses, spec.wildcards, D.Faults(listings=dict(f.listings), drop=f.drop - {p}))


def valid(prop: str, spec: Spec) -> bool:
    """Whether a shrunk spec still meets its property's preconditions: an
    omitted child is still a child named there (model 2, detectable); a
    dropped place is still a place of the scope (model 3)."""
    if prop == "short_named_listings":
        for (level, parents), omitted in spec.faults.listings.items():
            named = named_here(spec.tree, spec.clauses, level, parents) & set(spec.tree.children(parents))
            if not isinstance(omitted, tuple) or not set(omitted) <= named:
                return False
    if prop in ("dropped_from_wildcards",):
        if not spec.faults.drop <= O.places_in_scope(spec.tree, spec.clauses):
            return False
    if prop == "named_never_complete_unmet":
        for (level, parents), what in spec.faults.listings.items():
            if isinstance(what, tuple):
                named = named_here(spec.tree, spec.clauses, level, parents) & set(spec.tree.children(parents))
                if not set(what) <= named:
                    return False
    return True


def _family(problems: list) -> str:
    return problems[0].split(":")[0] if problems else ""


def shrink(prop: str, spec: Spec, *, rounds: int = 200) -> Spec:
    """A smaller spec that still fails ``prop`` with the same first kind of
    problem, by greedy one-step reductions (bounded by ``rounds``)."""
    problems, _ = check(prop, spec, random.Random(0))
    family = _family(problems)
    if not problems:
        return spec
    for _ in range(rounds):
        for candidate in _smaller(spec):
            if not valid(prop, candidate):
                continue
            try:
                got, _ = check(prop, candidate, random.Random(0))
            except ValueError:
                continue
            if got and _family(got) == family:
                spec = candidate
                break
        else:
            return spec
    return spec


# --------------------------------------------------------------------------
# Families of failure
# --------------------------------------------------------------------------

#: The known families of failure, and OTHER for a failure none of them
#: explains (a sweep fails on OTHER: it would be a new family).
EMPTY_WILDCARD = "a: named code settled by an empty wildcard reply"
SHORT_NAMED = "b: listing left out a child a clause names"
RETRY_LOSES = "c: after a failed listing, a named code is lost (retry or first run)"
INTERNAL = "d: internal-error placeholder instead of a correct incomplete result"
JOIN_EMPTY = "e: join left empty after its rows were set aside"
OTHER = "OTHER"
FAMILIES = (EMPTY_WILDCARD, SHORT_NAMED, RETRY_LOSES, INTERNAL, JOIN_EMPTY, OTHER)

_PLACE = re.compile(r"\(((?:'[^']*'(?:, )?)+),?\)")
_CONSEQUENCES = ("a retry with nothing wrong is not complete", "second retry: sent", "fresh run: not complete",
                 "retry: holds")
_PHASES = {"": ("first",), "first run": ("first",), "first": ("first",), "retry": ("first", "retry1"),
           "retry1": ("first", "retry1"), "retry2": ("first", "retry1", "retry2"), "fresh run": ("fresh",),
           "reordered": ("first",)}


def _places(text: str) -> list:
    return [tuple(x.strip("'") for x in m.group(1).split(", ") if x) for m in _PLACE.finditer(text)]


def _label(problem: str) -> str:
    head = problem.split(":", 1)[0]
    return head if head in _PHASES else ""


def _place_family(spec: Spec, case: D.TreeCase, place: tuple, phases: tuple) -> str:
    tree = spec.tree
    for (level, parents), what in spec.faults.listings.items():
        if what == "fail":
            continue
        kids = set(tree.children(parents))
        omitted = kids if what == "empty" else set(what)
        named = named_here(tree, spec.clauses, level, parents) & kids & omitted
        k = len(parents)
        if len(place) > k and place[:k] == parents and place[k] in named:
            return SHORT_NAMED
    covering = [x for x in case.trace if x.phase in phases and x.kind in ("data", "confirm") and not x.failed
                and case.covers(x, place)]
    if (not any(place in x.answered or not case.is_wildcard(x) for x in covering)
            and any(not x.answered for x in covering)):
        # never asked for exactly, never shown, and a wildcard reply covering
        # it came back empty
        return EMPTY_WILDCARD
    if any(what == "fail" for what in spec.faults.listings.values()) and _fresh_meets(case, place):
        return RETRY_LOSES
    return OTHER


def _fresh_meets(case: D.TreeCase, place: tuple) -> bool:
    """Whether the fresh healthy run of the last check holds ``place`` or
    has an answer for exactly it."""
    fresh = LAST["out"].fresh
    if fresh is None:
        return False
    return place in D.result_places(fresh, case.tree.levels) or place in case.answered_none(("fresh",), [place])


def classify(problems: list) -> list:
    """The family of each problem of the last check run (``LAST``), in
    order. A problem that only follows from another (a retry not complete,
    a second retry that sends, a retry holding other places than the fresh
    run) takes the families of the case's other problems; alone, it is
    OTHER."""
    spec, case = LAST["spec"], LAST["case"]
    chunked = len(case.measure_names) > 1
    out: list = []
    pending = []
    for i, p in enumerate(problems):
        if "internal error" in p:
            out.append({JOIN_EMPTY if chunked else INTERNAL})
        elif p.startswith(_CONSEQUENCES) or any(c in p for c in _CONSEQUENCES):
            out.append(None)
            pending.append(i)
        else:
            places = _places(p)
            if not places or not any(k in p for k in ("missing", "named codes")):
                out.append({OTHER})
                continue
            phases = _PHASES[_label(p)]
            out.append({_place_family(spec, case, x, phases) for x in places})
    primary = set().union(*[f for f in out if f]) if any(out) else set()
    for i in pending:
        out[i] = primary or {OTHER}
    return [sorted(f) for f in out]


def case_families(problems: list) -> list:
    """The sorted families of one failing case."""
    return sorted(set().union(*[set(f) for f in classify(problems)])) if problems else []
