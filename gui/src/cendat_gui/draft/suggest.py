"""Suggestions for the pane's five fields. No Qt here.

Pure functions over what the catalog's reads gave (and the reference list
of place names). Each returns at most a few :class:`Suggestion` values,
best first; text in them comes from the service and is shown as plain
text.

* Product: a path (``acs/acs5``, ``acs5``) or words (``5-year``); product
  families, each with its range of vintages.
* Vintages: a year or a range (``2019-2023``) of the chosen family's
  vintages.
* Geography levels: a name (``tract``) or a summary level (``140``); a level
  whose name repeats under different parents is told apart by its parents.
* Within: ``United States``; a state by name, postal abbreviation or
  two-digit code; a county by name or five-digit code, with its state. A
  complete code the reference list lacks is still offered, as a code
  without a name.
* Variables: an identifier (``B19013_001E``, ``B19013``) or words from
  labels: tables (groups) and single variables, matched over a
  :class:`VariableIndex` (built once per read; matching checks its cancel
  token every few thousand records and returns the first matches with a
  count of the rest).
"""

from __future__ import annotations

import re
import time
from array import array
from bisect import bisect_right
from itertools import accumulate
from operator import attrgetter
from dataclasses import dataclass
from typing import Any, Optional

from . import places
from .compile import years_text
from .model import LevelChoice

LIMITS = {"product": 7, "vintages": 6, "levels": 7, "within": 8, "tables": 3, "variables": 5}
#: How many records variable matching looks at between looks at its cancel token.
CANCEL_EVERY = 4096
#: Families shown first when they match equally (the common ones).
FEATURED = ("acs/acs5", "acs/acs1", "dec/dhc", "dec/pl", "acs/acs5/subject", "acs/acs5/profile", "acs/acs1/pums")
#: Common levels first when they match equally.
LEVEL_ORDER = ("us", "region", "division", "state", "county", "county subdivision", "tract", "block group", "place",
               "metropolitan statistical area/micropolitan statistical area", "zip code tabulation area")
YEAR_RANGE = re.compile(r"^\s*(\d{4})\s*(?:-|–|to)\s*(\d{4})\s*$")


@dataclass(frozen=True)
class Suggestion:
    """One line of a field's suggestion list: ``value`` is what taking it
    gives; ``text`` and ``meta`` are what it shows; ``on`` that it is
    already chosen; ``disabled`` that it cannot be taken."""

    value: Any
    text: str
    meta: str = ""
    on: bool = False
    disabled: bool = False


@dataclass(frozen=True)
class Family:
    """A product family: its dataset path, its newest vintage's title, its
    vintages ascending and its kind."""

    dataset: str
    title: str
    vintages: tuple
    kind: str = "aggregate"


def families(records: Any) -> tuple:
    """The catalog's product records as families, by dataset path."""
    by: dict = {}
    for r in records:
        entry = by.setdefault(r.ref.dataset, {"title": r.title, "newest": r.ref.vintage, "years": set(), "kind": r.kind})
        entry["years"].add(r.ref.vintage)
        if r.ref.vintage >= entry["newest"]:
            entry["newest"], entry["title"], entry["kind"] = r.ref.vintage, r.title, r.kind
    return tuple(Family(d, e["title"], tuple(sorted(e["years"])), e["kind"]) for d, e in sorted(by.items()))


def _words(text: str) -> list:
    return [w for w in re.split(r"[\s,;/]+", text.lower()) if w]


def _all_words(haystack: str, words: list) -> bool:
    return all(w in haystack for w in words)


# --------------------------------------------------------------------------
# Product
# --------------------------------------------------------------------------


def suggest_products(text: str, fams: tuple, current: Optional[str] = None) -> list:
    q = text.strip().lower()
    if not q:
        return []
    words = _words(q)
    hits = []
    for f in fams:
        segments = f.dataset.split("/")
        if f.dataset == q or q in segments:
            tier = 0
        elif f.dataset.startswith(q):
            tier = 1
        elif _all_words(f"{f.dataset.replace('/', ' ')} {f.title.lower()}", words):
            tier = 2
        else:
            continue
        rank = FEATURED.index(f.dataset) if f.dataset in FEATURED else len(FEATURED)
        hits.append((tier, rank, len(segments), f.dataset, f))
    hits.sort(key=lambda h: h[:4])
    return [Suggestion(f.dataset, f"{f.dataset}  {f.title}", f"{f.kind} · {years_text(f.vintages)}", on=f.dataset == current)
            for *_, f in hits[:LIMITS["product"]]]


# --------------------------------------------------------------------------
# Vintages
# --------------------------------------------------------------------------


def parse_years(text: str) -> list:
    """The years typed: one, several, or a range (``2019-2023``)."""
    m = YEAR_RANGE.match(text)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        a, b = min(a, b), max(a, b)
        return list(range(a, b + 1)) if b - a <= 200 else []
    return [int(s) for s in re.split(r"[\s,;]+", text.strip()) if re.fullmatch(r"\d{4}", s)]


def suggest_vintages(text: str, available: tuple, chosen: tuple, dataset: Optional[str]) -> list:
    q = text.strip()
    if not q:
        return []
    years = parse_years(q)
    out = []
    if years:
        ok = [y for y in years if not available or y in available]
        no = [y for y in years if y not in ok]
        if ok:
            meta = "already in the query" if all(y in chosen for y in ok) else (
                "one combined table across vintages" if len(ok) + len(chosen) > 1 else "")
            out.append(Suggestion(tuple(ok), f"Add {years_text(ok)}", meta, on=all(y in chosen for y in ok)))
        if no and dataset:
            out.append(Suggestion(None, f"{years_text(no)}: not published for {dataset}",
                                  f"it has {years_text(available)}", disabled=True))
        return out
    if q.isdigit():
        found = [y for y in available if str(y).startswith(q)][-LIMITS["vintages"]:]
        return [Suggestion((y,), str(y), "in the query" if y in chosen else "", on=y in chosen) for y in reversed(found)]
    return []


# --------------------------------------------------------------------------
# Geography levels
# --------------------------------------------------------------------------


def _level_rank(ref: Any) -> tuple:
    rank = LEVEL_ORDER.index(ref.name) if ref.name in LEVEL_ORDER else len(LEVEL_ORDER)
    return (rank, len(ref.requires), ref.name, ref.requires)


def suggest_levels(text: str, levels: tuple, chosen: tuple) -> list:
    """``levels``: the catalog's LevelRef values (those of the newest chosen
    vintage). A name that repeats is told apart by its parents."""
    q = text.strip()
    if not q:
        return []
    lq = q.lower()
    words = _words(q)
    counts: dict = {}
    for ref in levels:
        counts[ref.name] = counts.get(ref.name, 0) + 1
    chosen_keys = {c.key for c in chosen}
    hits = []
    for ref in levels:
        sumlev = ref.sumlev or ""
        if sumlev and sumlev == q:
            hit = 0
        elif sumlev and sumlev.startswith(q) and q.isdigit():
            hit = 1
        elif ref.name.lower() == lq:
            hit = 1
        elif _all_words(ref.name.lower(), words):
            hit = 2
        else:
            continue
        hits.append((hit, _level_rank(ref), ref))
    hits.sort(key=lambda h: h[:2])
    out = []
    for _hit, _rank, ref in hits[:LIMITS["levels"]]:
        choice = LevelChoice.of(ref)
        parents = " › ".join(ref.requires)
        if counts[ref.name] > 1:
            meta = f"in {parents}" if parents else "top level"
            meta += f" · one of {counts[ref.name]} levels named {ref.name}"
        else:
            meta = f"within {parents}" if parents else "top level"
        text_ = f"{ref.sumlev}  {ref.name}" if ref.sumlev else ref.name
        out.append(Suggestion(choice, text_, meta, on=choice.key in chosen_keys))
    return out


# --------------------------------------------------------------------------
# Within
# --------------------------------------------------------------------------

NATION_WORDS = "united states us usa nation national whole nation every state all states"
_COUNTY_FORMS: list = []


def _county_forms() -> list:
    """``(code, name, lower-case name, lower-case "name state")`` of every
    county of the reference list, made once."""
    if not _COUNTY_FORMS:
        for code, name in places.COUNTIES.items():
            low = name.lower()
            _COUNTY_FORMS.append((code, name, low, f"{low} {places.state_label(code[:2]).lower()}"))
    return _COUNTY_FORMS


def suggest_within(text: str, scope: Any) -> list:
    """``value``: ``("us",)``, ``("state", code)`` or ``("county", state,
    county)``."""
    q = text.strip()
    if not q:
        return []
    lq = q.lower()
    words = _words(q)
    in_query = {s.state: s for s in getattr(scope, "states", ())}
    nation = getattr(scope, "kind", "") == "nation"
    out: list = []
    if lq in ("us", "usa") or _all_words(NATION_WORDS, words):
        out.append((0, 0, Suggestion(("us",), "United States", "the whole nation: every state, DC and Puerto Rico",
                                     on=nation)))
    digits = q.isdigit()
    for code, (name, abbr) in places.STATES.items():
        exact = name.lower() == lq or abbr.lower() == lq or code == q
        if exact or (digits and len(q) < 2 and code.startswith(q)) or (not digits and _all_words(name.lower(), words)):
            meta = "state" + (" · in the query" if code in in_query else "")
            out.append((0 if exact else 1, 0, Suggestion(("state", code), f"{name}  {code}", meta, on=code in in_query)))
    if digits and len(q) == 2 and q not in places.STATES:
        out.append((0, 0, Suggestion(("state", q), f"state {q}", "a state code the names list lacks")))
    if digits and len(q) == 5 and q not in places.COUNTIES:
        out.append((0, 0, Suggestion(("county", q[:2], q[2:]), f"county {q[2:]} of {places.state_label(q[:2])}  {q}",
                                     "a county code the names list lacks")))
    if not digits or len(q) >= 3:
        counties = []
        for code, name, low, with_state in _county_forms():
            state = code[:2]
            if digits:
                if not code.startswith(q):
                    continue
                exact = code == q
            else:
                if not _all_words(with_state, words):
                    continue
                exact = low == lq or low.removesuffix(" county") == lq or low.removesuffix(" parish") == lq
            entry = in_query.get(state)
            on = entry is not None and entry.counties is not None and code[2:] in entry.counties
            meta = f"county in {places.state_label(state)}"
            if entry is not None and entry.counties is None:
                meta += f" · narrows {places.state_label(state)} from every county to those you pick"
            first = 0 if state in in_query else 1
            counties.append((0 if exact else 2, first,
                             Suggestion(("county", state, code[2:]), f"{name}, {places.postal(state) or state}  {code}",
                                        meta, on=on)))
            if len(counties) > 400:
                break
        out += counties
    out.sort(key=lambda h: (h[0], h[1]))
    return [s for *_, s in out[:LIMITS["within"]]]


# --------------------------------------------------------------------------
# Variables
# --------------------------------------------------------------------------


def _turn(cancel: Any) -> None:
    """Between pieces of a long match on a worker: stop when cancelled, and
    let the window's thread have the interpreter for a moment."""
    if cancel is not None and cancel.cancelled:
        from cendat.contracts.catalog import cancelled_error

        raise cancelled_error()
    time.sleep(0)


def short_label(label: str) -> str:
    """A variable's label with the service's separators made readable."""
    return label.replace("!!", " › ").replace(":", "").strip()


#: Separators no label holds (labels that hold one have it replaced): between
#: records, and between a record's identifier and its label.
RECORD = "\x1f"
FIELD = "\x1e"
#: Records handled per slice while the search form is built.
SLICE = 4096


def _plain(text: str) -> str:
    return text.replace(RECORD, " ").replace(FIELD, " ")


class VariableIndex:
    """The search form of one product's variables and groups, built once
    per read. Attribute columns (margins, annotations), predicates and the
    identifier columns are left out: they are not chosen one by one.

    The form is one lower-cased text, ``RECORD name FIELD label RECORD
    name FIELD label … RECORD``, and an ``array`` of where each record
    starts in it, so that matching is a few ``str.find`` calls and a bisect
    into the starts, never a step per record. It is built in slices of
    :data:`SLICE` records, with joins and ``lower()`` (C-level calls), and
    between slices it looks at ``cancel`` and lets the window's thread have
    the interpreter."""

    def __init__(self, variables: Any, groups: Any = (), cancel: Any = None) -> None:
        records = list(variables)
        names: list = []
        labels: list = []
        parts: list = [RECORD]
        starts = array("q")
        position = 1
        members: dict = {}
        group_of: dict = {}
        for first in range(0, len(records), SLICE):
            _turn(cancel)
            chunk = [r for r in records[first:first + SLICE]
                     if not r.predicate_only and r.attribute_of is None and r.name not in ("NAME", "GEO_ID")]
            chunk_names = list(map(attrgetter("name"), chunk))
            raw = [x or "" for x in map(attrgetter("label"), chunk)]
            for name, gs in zip(chunk_names, map(attrgetter("groups"), chunk)):
                for g in gs:
                    members.setdefault(g, []).append(name)
                if len(gs) == 1:
                    group_of[name] = gs[0]
            joined_raw = "".join(raw)
            if RECORD in joined_raw or FIELD in joined_raw:
                raw = [_plain(x) for x in raw]
            names_text = "".join(chunk_names)
            if RECORD in names_text or FIELD in names_text:
                chunk_names_plain = [_plain(x) for x in chunk_names]
            else:
                chunk_names_plain = chunk_names
            entries = list(map(FIELD.join, zip(chunk_names_plain, raw)))
            lengths = list(map(len, entries))
            starts.extend(accumulate(lengths[:-1], lambda a, n: a + n + 1, initial=position) if entries else ())
            text = RECORD.join(entries).lower().replace("!!", "  ")  # the same length: the starts hold
            if entries:
                parts.append(text)
                parts.append(RECORD)
                position += len(text) + 1
            names.extend(chunk_names)
            labels.extend(raw)
        _turn(cancel)
        self.text = "".join(parts)
        self.starts = starts
        self.names = names
        self.labels = labels
        self.members = {g: tuple(sorted(v)) for g, v in members.items()}
        self.group_of = group_of
        self.tables = tuple((g.name, g.description or "") for g in groups)
        self.table_lower = [d.lower() for _, d in self.tables]
        self.position = dict(zip(names, range(len(names))))
        self.table_title = dict(self.tables)

    def __len__(self) -> int:
        return len(self.names)

    def label(self, name: str) -> str:
        """A variable's label, readable (empty when it has none here)."""
        k = self.position.get(name)
        return short_label(self.labels[k]) if k is not None else ""

    def estimates(self, table: str) -> tuple:
        """The table's estimates in this product (``()`` when it has no such
        table)."""
        return self.members.get(table, ())

    def record_at(self, position: int) -> int:
        """The record whose text holds ``position``."""
        return bisect_right(self.starts, position) - 1

    def record_text(self, k: int) -> str:
        end = self.starts[k + 1] - 1 if k + 1 < len(self.starts) else len(self.text) - 1
        return self.text[self.starts[k]:end]


@dataclass(frozen=True)
class VariableMatches:
    tables: tuple
    variables: tuple
    more: int  # matches not shown
    at_least: bool = False  # matching stopped at MATCH_CAP: "more" is a lower bound


#: Hits looked at between looks at the cancel token.
HITS_EVERY = 1024
#: Matching stops after this many matching variables: the count of the rest
#: is then "more than" (a word in nearly every label would otherwise make a
#: step for every record).
MATCH_CAP = 1000


def search_variables(index: VariableIndex, text: str, cancel: Any = None, chosen: tuple = (),
                     chosen_tables: tuple = ()) -> VariableMatches:
    """Tables and single variables matching ``text`` (an identifier or
    words of their labels), best first, with how many more matched. Each
    hit is found by ``str.find`` over the search form; only hits are
    looked at one by one."""
    q = text.strip()
    if not q:
        return VariableMatches((), (), 0)
    lq = q.lower()
    uq = q.upper()
    words = _words(q)
    ident = re.fullmatch(r"[A-Za-z0-9_]+", q) is not None
    table_hits = []
    for k, (name, _title) in enumerate(index.tables):
        un = name.upper()
        if ident and un == uq:
            tier = 0
        elif ident and un.startswith(uq):
            tier = 1
        elif _all_words(index.table_lower[k], words):
            tier = 2
        else:
            continue
        table_hits.append((tier, name, k))
    limit = LIMITS["variables"]
    hits: dict = {}  # record -> tier
    body = index.text
    looked = 0
    if ident:
        # Identifiers that begin with what was typed: the text after a record separator.
        needle = RECORD + lq
        at = body.find(needle)
        while at >= 0:
            k = index.record_at(at + 1)
            hits[k] = 0 if body.startswith(FIELD, at + 1 + len(lq)) else 1
            if len(hits) >= MATCH_CAP:
                break
            looked += 1
            if looked % HITS_EVERY == 0:
                _turn(cancel)
            at = body.find(needle, at + 1)
    # Words: the longest word is found, the others checked in its record.
    if words:
        key = max(words, key=len)
        others = [w for w in words if w is not key]
        at = body.find(key)
        while at >= 0:
            k = index.record_at(at)
            if k >= 0 and k not in hits:
                record = index.record_text(k)
                if all(w in record for w in others) and (not ident or FIELD in record):
                    hits[k] = 2
                    if len(hits) >= MATCH_CAP:
                        break
            looked += 1
            if looked % HITS_EVERY == 0:
                _turn(cancel)
            following = index.starts[k + 1] if k + 1 < len(index.starts) else len(body)
            at = body.find(key, max(at + 1, following))
    _turn(cancel)
    ranked = sorted(hits.items(), key=lambda kv: (kv[1], kv[0]))
    table_hits.sort()
    tables = tuple(Suggestion(("table", name), f"{name}  {index.tables[k][1]}",
                              f"table · {len(index.estimates(name)):,} estimates", on=name in chosen_tables)
                   for _t, name, k in table_hits[:LIMITS["tables"]])
    variables = tuple(Suggestion(("variable", index.names[k]), f"{index.names[k]}  {short_label(index.labels[k])}",
                                 _in_table(index, index.names[k]), on=index.names[k] in chosen)
                      for k, _t in ranked[:limit])
    more = max(0, len(table_hits) - len(tables)) + max(0, len(ranked) - len(variables))
    return VariableMatches(tables, variables, more, len(hits) >= MATCH_CAP)


def _in_table(index: VariableIndex, name: str) -> str:
    group = index.group_of.get(name)
    if group is None:
        return "variable"
    title = index.table_title.get(group, "")
    return f"variable in {group}" + (f" {title}" if title else "")
