"""``recents.json``: the last queries that were run, with the date each was
run, and no results. No Qt imports.

::

    {"schema": 1, "entries": [{"run_at": "...Z", "query": {...}, "recipe": {...} | null}, ...]}

Newest first, at most :data:`MAX_ENTRIES`; running a query already in the
list moves it to the top (queries are compared by their digest). Each
query is read back by the engine's own reader (``Query.from_json``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cendat.contracts import Query, QueryError

from . import atomic
from .guard import KeyGuard
from .jsonfile import Fields, StoreError, check_schema, encode, iso, read_document
from .querydoc import MAX_APP_BYTES

SCHEMA = 1
MAX_ENTRIES = 20
#: A query is at most 5,000,000 bytes (the engine's limit) and a recipe 64 KiB.
MAX_BYTES = MAX_ENTRIES * (5_000_000 + MAX_APP_BYTES + 1024) + 1024


@dataclass(frozen=True)
class Recent:
    query: Query
    run_at: datetime
    recipe: dict | None = None


def _entry(value: Any, i: int, path: Any) -> Recent:
    f = Fields(value, f"entry {i + 1} of the recent queries", path)
    run_at = f.time("run_at")
    recipe = f.json_object("recipe", max_bytes=MAX_APP_BYTES, default=None)
    raw = f.json_object("query", max_bytes=5_000_000)
    try:
        query = Query.from_json(raw)
    except QueryError as exc:
        raise StoreError(f"Entry {i + 1} of the recent queries is not a query the app can read ({exc}).", path=path) from None
    return Recent(query, run_at, recipe)


def load_recents(path: Any) -> list[Recent]:
    """The recent queries, newest first; none when there is no file."""
    document = read_document(path, limit=MAX_BYTES, what="recent queries file")
    if document is None:
        return []
    document = check_schema(document, current=SCHEMA, what="recent queries file", path=path)
    entries = Fields(document, "the recent queries file", path).items("entries", max_items=MAX_ENTRIES)
    return [_entry(value, i, path) for i, value in enumerate(entries)]


def save_recents(path: Any, recents: list[Recent], guard: KeyGuard, *, ops: atomic.Ops | None = None) -> None:
    if len(recents) > MAX_ENTRIES:
        raise ValueError(f"at most {MAX_ENTRIES} recent queries are kept")
    document = {
        "schema": SCHEMA,
        "entries": [{"run_at": iso(r.run_at), "query": r.query.to_json(), "recipe": r.recipe} for r in recents],
    }
    data = encode(document)
    guard.check(data, "list of recent queries", path)
    atomic.write_file(path, data, what="recent queries file", ops=ops)


def add_recent(path: Any, query: Query, run_at: datetime, guard: KeyGuard, *, recipe: dict | None = None,
               ops: atomic.Ops | None = None) -> list[Recent]:
    """Put ``query`` at the top of the list (once) and write it. A file that
    cannot be read is started afresh rather than blocking a run."""
    try:
        current = load_recents(path)
    except StoreError:
        current = []
    digest = query.digest()
    kept = [r for r in current if r.query.digest() != digest]
    recents = [Recent(query, run_at, recipe), *kept][:MAX_ENTRIES]
    save_recents(path, recents, guard, ops=ops)
    return recents
