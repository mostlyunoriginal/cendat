"""What the pane says about a draft, in words. No Qt here.

The scope's one-line summary (:func:`within_summary`), what is still needed
(:func:`needed`), and the summary of a change of product
(:func:`change_lines`, :func:`change_notice`).
"""

from __future__ import annotations

from typing import Any, Optional

from . import places
from .compile import NEEDED, Compiled, years_text
from .model import NATION, OTHER, STATES, UNSET, Draft

#: Level names whose plural is not the name with an "s".
PLURALS = {
    "us": "the nation", "county": "counties", "county subdivision": "county subdivisions",
    "zip code tabulation area": "ZIP code tabulation areas", "public use microdata area": "PUMAs",
    "congressional district": "congressional districts", "block group": "block groups",
}


def plural(name: str) -> str:
    """A level's places, in the plural ("counties", "tracts")."""
    if name in PLURALS:
        return PLURALS[name]
    if name.endswith(")") or len(name) > 40:
        return f"areas of the level {name}"
    if name.endswith("y") and not name.endswith(("ay", "ey", "oy")):
        return name[:-1] + "ies"
    if name.endswith(("s", "x", "ch", "sh")):
        return name + "es"
    return name + "s"


def count(n: int, one: str, many: Optional[str] = None) -> str:
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def listing(words: list) -> str:
    """"a", "a and b", "a, b and c"."""
    words = [w for w in words if w]
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def _states(draft: Draft) -> str:
    states = draft.scope.states
    if len(states) > 4:
        return count(len(states), "state")
    return listing([places.state_label(s.state) for s in states])


def within_summary(draft: Draft) -> str:
    """What the scope returns, in one line ("Returns every county in
    California and New York: 120 counties.")."""
    scope = draft.scope
    levels = draft.levels
    if scope.kind == OTHER:
        return f"Clauses from the query as written: {len(scope.clauses)} (shown as text; replace them to edit)."
    if scope.kind == UNSET:
        if levels and all("state" not in lv.hierarchy for lv in levels):
            return "These levels are nationwide: no state is needed."
        return "Type a state, a county or “United States”; several states can be chosen."
    if not levels:
        where = "The whole nation" if scope.kind == NATION else _states(draft)
        return f"{where}. Choose geography levels to see what this returns."
    parts = []
    if scope.kind == NATION:
        for lv in levels:
            if lv.name == "us":
                parts.append("the nation")
            elif lv.name == "state" and not lv.requires:
                parts.append("every state, DC and Puerto Rico")
            else:
                parts.append(f"all {plural(lv.name)} in the nation")
        return "Returns " + listing(parts) + "."
    states = scope.states
    where = _states(draft)
    tail = ""
    for lv in levels:
        hierarchy = lv.hierarchy
        if "state" not in hierarchy:
            parts.append(f"all {plural(lv.name)} (the states do not narrow them)")
        elif lv.name == "state" and not lv.requires:
            parts.append(where)
        elif lv.name == "county" and lv.requires == ("state",):
            if all(s.counties is None for s in states):
                parts.append(f"every county in {where}")
                known = [places.county_count(s.state) for s in states]
                if all(known):
                    tail = f": {count(sum(known), 'county', 'counties')}"
            else:
                n = sum(len(s.counties) if s.counties is not None else (places.county_count(s.state) or 0)
                        for s in states)
                exact = all(s.counties is not None or places.county_count(s.state) for s in states)
                parts.append(f"{count(n, 'county', 'counties') if exact else 'the counties chosen'} in {where}")
        else:
            narrowed = any(s.counties is not None for s in states) and "county" in hierarchy
            parts.append(f"{plural(lv.name)} in {'the counties chosen in ' if narrowed else ''}{where}")
    return "Returns " + listing(parts) + tail + "."


def needed(compiled: Compiled) -> Optional[str]:
    """The first thing still needed, or the first reason the draft is not a
    query, in words (None when it compiles)."""
    if compiled.ok:
        return None
    if compiled.reasons:
        return compiled.reasons[0].text
    if compiled.waiting:
        return "Reading the product's metadata…"
    return NEEDED["variables"]


# --------------------------------------------------------------------------
# A change of product
# --------------------------------------------------------------------------


def change_lines(diff: Any) -> list:
    """The rows of the product-change dialog: ``(field, text, lost)``."""
    rows = [("Product", f"{diff.old or 'none'} → {diff.new}", False)]
    if diff.lost_vintages:
        kept = f"kept {years_text(diff.kept_vintages)}; " if diff.kept_vintages else ""
        rows.append(("Vintages", f"{kept}dropped {years_text(diff.lost_vintages)} (not published for {diff.new})", True))
    elif diff.kept_vintages:
        rows.append(("Vintages", f"kept {years_text(diff.kept_vintages)}", False))
    if diff.lost_levels:
        kept = f"kept {listing([lv.name for lv in diff.kept_levels])}; " if diff.kept_levels else ""
        rows.append(("Geography levels", f"{kept}dropped {listing([_level(lv) for lv in diff.lost_levels])}", True))
    elif diff.kept_levels:
        rows.append(("Geography levels", f"kept {listing([lv.name for lv in diff.kept_levels])}", False))
    lost = list(diff.lost_tables) + list(diff.lost_variables)
    kept_n = len(diff.kept_tables) + len(diff.kept_variables)
    if lost or kept_n:
        shown = ", ".join(lost[:6]) + (f" and {len(lost) - 6} more" if len(lost) > 6 else "")
        text = (f"kept {count(kept_n, 'table or variable', 'tables and variables')}" if kept_n else "none kept")
        rows.append(("Variables", text + (f"; dropped {shown}" if lost else ""), bool(lost)))
    return rows


def _level(level: Any) -> str:
    return f"{level.name} (in {' › '.join(level.requires)})" if level.requires else level.name


def change_notice(diff: Any) -> str:
    """The Undo notice after a change of product."""
    what = "with what it lacks dropped" if diff.loses else "nothing was lost"
    return f"Product changed from {diff.old or 'none'} to {diff.new}, {what}."


#: What each kind of planned request is, in the pane's words.
REQUEST_KINDS = {"data": "data", "lookup": "place lists", "confirm": "checks of named places", "join": "joins",
                 "geometry_count": "boundary counts", "geometry_page": "boundary pages", "geometry_join": "boundary joins"}


def plan_lines(summary: Any, warnings: Any = ()) -> list:
    """The request plan's preview in words, each figure saying what it is.

    ``requests_exact`` is one first send for every planned item that sends;
    ``requests_estimated`` includes those, and is the most first sends a run
    can make if replies have to be divided or checked; ``sends_ceiling`` is
    the most sends of every kind with every resend; ``resolve_sends`` what
    resolving the query already sent to make the plan.

    ``lookups_failed`` (read with ``getattr``: an engine's summary may not
    have it) counts the lists of places that could not be read: the
    preview is then incomplete, its first line says so, and the counts
    are worded as what could be planned without those lists."""
    failed = getattr(summary, "lookups_failed", 0) or 0
    exact, most = summary.requests_exact, summary.requests_estimated
    lines = []
    if failed:
        lines.append(f"This preview is incomplete: {count(failed, 'list')} of places could not be read, so the "
                     f"requests for the places in {'it' if failed == 1 else 'them'} are not counted.")
        first = count(exact, "request") + " could be planned without " + ("it" if failed == 1 else "them")
    else:
        first = count(exact, "request") + " planned"
    if most > exact:
        first += f" (up to {most:,} if replies have to be divided or checked)"
    lines.append(first + ".")
    kinds = tuple(getattr(summary, "requests_by_kind", ()) or ())
    if kinds:
        lines.append(("Could be planned: " if failed else "Planned: ")
                     + ", ".join(f"{n:,} {REQUEST_KINDS.get(k, k)}" for k, n in kinds) + ".")
    sent = getattr(summary, "resolve_sends", 0)
    lookups = getattr(summary, "lookups_sent", 0)
    said = f"Making the plan sent {count(sent, 'request')} (metadata and place lists"
    lines.append(said + (f"; {lookups:,} of them place lists)." if lookups else ")."))
    ceiling = getattr(summary, "sends_ceiling", 0)
    if ceiling:
        what = " for what could be planned," if failed else ""
        lines.append(f"At most {count(ceiling, 'send')} in all{what} with {count(summary.retries, 'retry', 'retries')} "
                     f"each.")
    open_ = getattr(summary, "unplanned_partitions", 0)
    if open_:
        lines.append(f"{count(open_, 'group')} of places are planned when the run lists them.")
    warnings = tuple(warnings)
    for w in warnings[:3]:
        lines.append(f"Note: {w}")
    if len(warnings) > 3:
        lines.append(f"…and {len(warnings) - 3} more notes.")
    return lines


__all__ = ["plan_lines", "change_lines", "change_notice", "count", "listing", "needed", "plural", "within_summary"]
