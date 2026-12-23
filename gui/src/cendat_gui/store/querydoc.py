"""The app's recipe in a query file, and the app's files in a saved result.
No Qt imports.

**Query file.** The engine's saved query (``save_query`` / ``load_query``)
with the recipe in the file's one reserved member, ``app``::

    {"schema": 1, "recipe": {...}}

at most 64 KiB as compact JSON (the engine's limit). The engine never
reads ``app`` and never looks there for a key, so the app checks the bytes
it puts there (:class:`~.guard.KeyGuard`). A file from someone else may
carry an ``app`` member from a newer app or a damaged one: the query is
still opened and the recipe is left out, with a reason
(:class:`QueryDocument`).

**Saved result.** The engine's archive with the app's own files in its
``app/`` folder (at most sixteen files and 1 MiB in all, the engine's
limits): ``query.cendat.json`` (the query file as above, so the folder
carries a file a colleague can open) and ``recipe.json`` (the ``app``
member alone). The engine checks every file's length and checksum when it
reads them back (``read_app_files``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cendat.contracts import Query, QueryError, QueryFileError, load_query, save_query
from cendat.contracts import errors as E
from cendat.engine import read_app_files

from .guard import KeyGuard
from .jsonfile import StoreError, check_schema, compact_size, parse

APP_SCHEMA = 1
#: The engine's limit on a query file's ``app`` member.
MAX_APP_BYTES = 64 * 1024
#: The engine's limits on a front end's files in a saved result.
MAX_RESULT_APP_FILES = 16
MAX_RESULT_APP_BYTES = 1024 * 1024
QUERY_FILE = "query.cendat.json"
RECIPE_FILE = "recipe.json"
SUFFIX = ".cendat.json"


@dataclass(frozen=True)
class QueryDocument:
    """A query read from a file, its recipe (None when it has none or it
    could not be read), and why the recipe was left out (or None)."""

    query: Query
    recipe: dict | None
    recipe_problem: str | None = None


def app_member(recipe: dict | None) -> dict:
    if recipe is not None and not isinstance(recipe, dict):
        raise TypeError("a recipe is a JSON object (a dict)")
    member = {"schema": APP_SCHEMA, "recipe": recipe}
    if compact_size(member) > MAX_APP_BYTES:
        raise StoreError(f"The recipe is larger than a query file holds ({MAX_APP_BYTES:,} bytes).", code="too_large")
    return member


def recipe_of(member: Any, where: str = "the query file's app member") -> tuple[dict | None, str | None]:
    """The recipe in an ``app`` member, or None and the reason it is left out."""
    if member is None:
        return None, None
    try:
        document = check_schema(member, current=APP_SCHEMA, what=where)
        recipe = document.get("recipe")
        if recipe is not None and not isinstance(recipe, dict):
            raise StoreError(f"In {where}, 'recipe' should be a JSON object; it was left out.")
        return recipe, None
    except StoreError as exc:
        return None, exc.message


def issue_of(exc: Exception) -> tuple[str, str]:
    """The first issue's code and message of an engine error."""
    issues = getattr(exc, "issues", None) or ()
    first = issues[0] if issues else None
    return (getattr(first, "code", "") or "", getattr(first, "message", None) or str(exc))


def _query_error(exc: Exception, path: Any) -> StoreError:
    """The app's error for the engine's refusal of a query file, told apart
    by the refusal's code (the engine's ``QUERY_FILE_CODES``)."""
    code, message = issue_of(exc)
    name = Path(path).name
    if code == E.FILE_NOT_FOUND:
        return StoreError(f"There is no query file at {name}.", path=path, code="missing")
    if code == E.QUERY_TOO_LARGE:
        return StoreError(f"The query file {name} is too large to be a query ({message})", path=path, code="too_large")
    if code == E.FILE_NEWER_SCHEMA:
        return StoreError(f"The query file {name} was written by a newer version of cendat. Update the app to open it.",
                          path=path, code="newer_schema")
    if code in (E.FILE_NOT_JSON, E.FILE_NOT_A_QUERY):
        return StoreError(f"{name} is not a query file.", path=path)
    if code == E.FILE_EXISTS:
        return StoreError(f"{name} already exists; it was not replaced.", path=path, code="write")
    if code == E.FILE_DAMAGED:
        return StoreError(f"The query file {name} could not be read or written: {message}", path=path)
    return StoreError(f"The query file {name} could not be read: {message}", path=path)


def save_query_file(path: Any, query: Query, recipe: dict | None, guard: KeyGuard, *, overwrite: bool = False) -> None:
    """Write a query file with the recipe in ``app``, after checking that
    nothing written holds a key. The engine writes it atomically."""
    member = app_member(recipe)
    guard.check(json.dumps(member, ensure_ascii=False), "recipe", path)
    guard.check(json.dumps(query.to_json(), ensure_ascii=False), "query", path)
    try:
        save_query(query, path, overwrite=overwrite, app=member)
    except (QueryError, QueryFileError) as exc:
        raise _query_error(exc, path) from None


def load_query_file(path: Any) -> QueryDocument:
    """Read a query file as a file from a stranger: the engine reads and
    checks the query; the recipe is read here and left out, with a reason,
    when it is from a newer app or damaged."""
    try:
        query, member = load_query(path, with_app=True)
    except (QueryError, QueryFileError) as exc:
        raise _query_error(exc, path) from None
    recipe, problem = recipe_of(member)
    return QueryDocument(query, recipe, problem)


def query_file_bytes(query: Query, recipe: dict | None) -> bytes:
    """The bytes of a query file holding ``query`` and ``recipe`` (what
    ``load_query`` reads back)."""
    document = {**query.to_json(), "app": app_member(recipe)}
    return (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def result_app_files(query: Query, recipe: dict | None, guard: KeyGuard, extra: dict | None = None) -> dict:
    """``{name: bytes}`` for a saved result's ``app/`` folder, checked for a
    key and against the engine's limits before anything is written."""
    files = {
        QUERY_FILE: query_file_bytes(query, recipe),
        RECIPE_FILE: (json.dumps(app_member(recipe), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"),
    }
    for name, data in (extra or {}).items():
        if name in files:
            raise ValueError(f"{name} is one of the app's own files")
        files[name] = bytes(data)
    if len(files) > MAX_RESULT_APP_FILES:
        raise StoreError(f"A saved result holds at most {MAX_RESULT_APP_FILES} of the app's files.", code="too_large")
    if sum(len(d) for d in files.values()) > MAX_RESULT_APP_BYTES:
        raise StoreError(f"The app's files in a saved result hold at most {MAX_RESULT_APP_BYTES:,} bytes.", code="too_large")
    for name, data in files.items():
        guard.check(data, f"app file {name}")
    return files


def save_result_folder(result: Any, folder: Any, query: Query, recipe: dict | None, guard: KeyGuard) -> Any:
    """Save ``result`` to the new folder ``folder`` with the app's files;
    the engine's ``ArchiveInfo``. The folder must not exist (callers
    replace folders through :func:`~.atomic.replace_folder`)."""
    files = result_app_files(query, recipe, guard)
    try:
        return result.save(folder, app_files=files)
    except (QueryError, QueryFileError) as exc:
        message = issue_of(exc)[1]
        raise StoreError(f"The result could not be saved: {message}", path=folder, code="write") from None


def read_result_recipe(folder: Any) -> tuple[dict | None, str | None]:
    """The recipe kept in a saved result, or None and the reason."""
    try:
        files = read_app_files(folder)
    except QueryFileError as exc:
        return None, issue_of(exc)[1]
    data = files.get(RECIPE_FILE)
    if data is None:
        return None, None
    if len(data) > MAX_APP_BYTES + 1024:
        return None, "The saved result's recipe is larger than the app writes; it was left out."
    try:
        member = parse(data, what="saved result's recipe")
    except StoreError as exc:
        return None, exc.message
    return recipe_of(member, "the saved result's recipe")
