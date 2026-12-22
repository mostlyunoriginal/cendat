"""The library: ``library/index.json`` and one folder per item. No Qt.

::

    library/index.json                  a cache of what the folders say
    library/items/<id>/item.json        {"schema": 1, "id", "name", "saved_at", "opened_at",
                                         "results": "none" | "inside" | "outside",
                                         "results_path": "..." (outside only)}
    library/items/<id>/query.cendat.json   the query file (recipe in ``app``)
    library/items/<id>/result/          the saved result, when kept inside

An item's folder is written whole before it appears under its name
(:func:`~.atomic.replace_folder`). The index lists, per item, its name, the
dates saved and last opened, its size, whether results are present and
where they are. It is a cache: when it is missing, unreadable, from another
schema, or does not list exactly the item folders there are, it is rebuilt
by reading the folders (:meth:`Library.rebuild_index`).

The library never holds a result the user did not save: the only call that
puts one there is :meth:`Library.save` with a result given.
"""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cendat.contracts import Query
from cendat.engine import archive_info

from . import atomic
from .guard import KeyGuard
from .jsonfile import Fields, StoreError, check_schema, encode, iso, read_document
from .querydoc import QUERY_FILE, QueryDocument, load_query_file, query_file_bytes, save_result_folder

SCHEMA = 1
INDEX_SCHEMA = 1
ITEM_FILE = "item.json"
RESULT = "result"
MAX_NAME = 200
MAX_ITEMS = 100_000
MAX_ITEM_BYTES = 64 * 1024
MAX_INDEX_BYTES = MAX_ITEMS * 2048
ITEM_ID = re.compile(r"[0-9a-f]{16}")
WHERE = ("none", "inside", "outside")


@dataclass(frozen=True)
class LibraryItem:
    id: str
    name: str
    saved_at: datetime
    opened_at: datetime | None
    results: str  # "none", "inside" or "outside"
    results_path: str | None = None
    size_bytes: int = 0
    results_present: bool = False

    def item_json(self) -> dict:
        return {
            "schema": SCHEMA,
            "id": self.id,
            "name": self.name,
            "saved_at": iso(self.saved_at),
            "opened_at": None if self.opened_at is None else iso(self.opened_at),
            "results": self.results,
            "results_path": self.results_path,
        }

    def index_json(self) -> dict:
        return {**self.item_json(), "size_bytes": self.size_bytes, "results_present": self.results_present}


def _item(document: dict, path: Any, *, indexed: bool) -> LibraryItem:
    where = "an entry of the library index" if indexed else "a library item's file"
    if not indexed:
        document = check_schema(document, current=SCHEMA, what="library item file", path=path)
    f = Fields(document, where, path)
    results = f.choice("results", WHERE)
    results_path = f.text("results_path", max_chars=4096, default=None)
    if results == "outside" and not (results_path and os.path.isabs(results_path)):
        raise f.fail("results_path", "the absolute path of the saved results")
    return LibraryItem(
        id=f.custom("id", _item_id, "an item id"),
        name=f.text("name", max_chars=MAX_NAME),
        saved_at=f.time("saved_at"),
        opened_at=f.time("opened_at", default=None),
        results=results,
        results_path=results_path if results == "outside" else None,
        size_bytes=f.integer("size_bytes", low=0, high=2**62, default=0) if indexed else 0,
        results_present=f.boolean("results_present", default=False) if indexed else False,
    )


def _item_id(value: Any) -> str:
    if not isinstance(value, str) or not ITEM_ID.fullmatch(value):
        raise ValueError
    return value


def _tree_bytes(path: Path) -> int:
    total = 0
    for here, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(here, name)).st_size
            except OSError:
                pass
    return total


class Library:
    def __init__(self, root: Any, guard: KeyGuard, *, ops: atomic.Ops | None = None,
                 now: Any = None) -> None:
        self.root = Path(root)
        self.items_dir = self.root / "items"
        self.index_file = self.root / "index.json"
        self.guard = guard
        self.ops = ops
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.rebuilt = False  # whether the last items() rebuilt the index

    # ------------------------------------------------------------- reading

    def folder(self, item_id: str) -> Path:
        return self.items_dir / _item_id(item_id)

    def _folder_ids(self) -> set[str]:
        try:
            names = os.listdir(self.items_dir)
        except FileNotFoundError:
            return set()
        except OSError as exc:
            raise StoreError(f"The library folder could not be read ({type(exc).__name__}).", path=self.items_dir) from None
        return {n for n in names if ITEM_ID.fullmatch(n) and os.path.isdir(self.items_dir / n)}

    def _read_index(self) -> list[LibraryItem] | None:
        try:
            document = read_document(self.index_file, limit=MAX_INDEX_BYTES, what="library index")
            if document is None:
                return None
            document = check_schema(document, current=INDEX_SCHEMA, what="library index", path=self.index_file)
            entries = Fields(document, "the library index", self.index_file).items("items", max_items=MAX_ITEMS)
            return [_item(e, self.index_file, indexed=True) for e in entries]
        except StoreError:
            return None

    def recover(self) -> list[str]:
        """Finish or undo what a crash interrupted: an item folder half
        written or half deleted, a result being replaced, the index being
        written. Run at start (and by :meth:`rebuild_index`)."""
        done = list(atomic.recover(self.index_file, ops=self.ops))
        try:
            names = os.listdir(self.items_dir)
        except OSError:
            names = []
        stray = re.compile(r"\.+([0-9a-f]{16})\.(?:tmp|new|old)-.*")
        for item_id in sorted({m.group(1) for m in map(stray.fullmatch, names) if m}):
            done.extend(atomic.recover(self.items_dir / item_id, ops=self.ops))
        return done

    def items(self) -> list[LibraryItem]:
        """Every item, newest first, from the index, rebuilt when it is
        missing or wrong."""
        indexed = self._read_index()
        ids = self._folder_ids()
        if indexed is not None and {i.id for i in indexed} == ids and len(indexed) == len(ids):
            self.rebuilt = False
            return indexed
        self.rebuilt = True
        return self.rebuild_index()

    def read_item(self, item_id: str) -> LibraryItem:
        folder = self.folder(item_id)
        document = read_document(folder / ITEM_FILE, limit=MAX_ITEM_BYTES, what="library item file")
        if document is None:
            raise StoreError("This library item has no item file; it is incomplete.", path=folder, code="missing")
        item = _item(document, folder / ITEM_FILE, indexed=False)
        if item.id != item_id:
            raise StoreError("This library item's file names another item; it is damaged.", path=folder)
        return self._measured(item)

    def _measured(self, item: LibraryItem) -> LibraryItem:
        folder = self.folder(item.id)
        size = _tree_bytes(folder)
        present = False
        if item.results == "inside":
            present = (folder / RESULT).is_dir()
        elif item.results == "outside" and item.results_path:
            try:
                info = archive_info(item.results_path)
                size += info.bytes_on_disk
                present = True
            except Exception:  # noqa: BLE001 - absent, moved or unreadable: not present
                present = False
        return replace(item, size_bytes=size, results_present=present)

    def rebuild_index(self) -> list[LibraryItem]:
        """Read every item folder and write the index again. A folder that
        cannot be read is left out of the index (and left on disk)."""
        self.recover()
        items = []
        for item_id in sorted(self._folder_ids()):
            atomic.recover(self.folder(item_id) / RESULT, ops=self.ops)
            try:
                item = self.read_item(item_id)
            except StoreError:
                continue
            if item.results != "inside" and (self.folder(item_id) / RESULT).exists():
                # results dropped by delete_results, whose deletion was cut short
                atomic.remove_folder(self.folder(item_id) / RESULT, ops=self.ops)
                item = self._measured(item)
            items.append(item)
        items.sort(key=lambda i: i.saved_at, reverse=True)
        self._write_index(items)
        return items

    def _write_index(self, items: list[LibraryItem]) -> None:
        document = {"schema": INDEX_SCHEMA, "items": [i.index_json() for i in items]}
        data = encode(document)
        self.guard.check(data, "library index", self.index_file)
        self.root.mkdir(parents=True, exist_ok=True)
        atomic.write_file(self.index_file, data, what="library index", ops=self.ops)

    def total_bytes(self) -> int:
        return sum(i.size_bytes for i in self.items())

    # ------------------------------------------------------------- writing

    def save(self, name: str, query: Query, *, recipe: dict | None = None, result: Any = None,
             results_folder: Any = None) -> LibraryItem:
        """Save a query (and, only when given, its result) as a new item.
        The result goes in the item (``inside``) or, with
        ``results_folder``, to that folder, which must not exist yet
        (``outside``)."""
        if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME:
            raise ValueError(f"a library item's name is text of 1 to {MAX_NAME} characters")
        self.guard.check(name, "library item's name")
        if results_folder is not None and result is None:
            raise ValueError("a results folder needs a result to save")
        item_id = secrets.token_hex(8)
        where = "none" if result is None else ("outside" if results_folder is not None else "inside")
        outside = None
        if where == "outside":
            outside = os.path.abspath(os.fspath(results_folder))
            self.guard.check(outside, "results folder's path")
        item = LibraryItem(item_id, name, self._now(), None, where, outside)
        item_bytes = encode(item.item_json())
        self.guard.check(item_bytes, "library item")
        query_bytes = query_file_bytes(query, recipe)
        self.guard.check(query_bytes, "recipe")
        if where == "outside":
            # The engine refuses a folder that exists, so a folder there
            # after this call is one this call made.
            save_result_folder(result, outside, query, recipe, self.guard)
        ops = self.ops or atomic.DEFAULT_OPS

        def fill(tmp: Path) -> None:
            ops.mkdir(tmp)
            atomic.write_file(tmp / QUERY_FILE, query_bytes, what="query file", ops=self.ops)
            if where == "inside":
                save_result_folder(result, tmp / RESULT, query, recipe, self.guard)
            atomic.write_file(tmp / ITEM_FILE, item_bytes, what="library item file", ops=self.ops)

        try:
            self.items_dir.mkdir(parents=True, exist_ok=True)
            atomic.replace_folder(self.folder(item_id), fill, what="library item", ops=self.ops)
        except BaseException:
            if outside is not None:
                # Leave no trace: the results folder this call made goes too
                # (with the real file system, whatever failed in the item's
                # write). A crash here instead leaves a complete saved result
                # in the folder the user chose, and no item.
                try:
                    atomic.DEFAULT_OPS.remove_tree(Path(outside))
                except OSError:
                    pass
            raise
        try:
            self._update_index(lambda items: [self._measured(item), *items])
        except StoreError:
            pass  # the item is saved; the index is a cache, rebuilt at the next read
        return self._measured(item)

    def _update_index(self, change: Any) -> None:
        indexed = self._read_index()
        ids = self._folder_ids()
        if indexed is None:
            self.rebuild_index()
            return
        items = [i for i in change(indexed) if i.id in ids]
        if {i.id for i in items} != ids:
            self.rebuild_index()
            return
        self._write_index(items)

    def open_query(self, item_id: str) -> QueryDocument:
        """The item's query and recipe; records the date it was opened."""
        document = load_query_file(self.folder(item_id) / QUERY_FILE)
        self.touch(item_id)
        return document

    def results_path(self, item_id: str) -> Path | None:
        item = self.read_item(item_id)
        if not item.results_present:
            return None
        return self.folder(item_id) / RESULT if item.results == "inside" else Path(item.results_path)

    def touch(self, item_id: str) -> LibraryItem:
        item = replace(self.read_item(item_id), opened_at=self._now())
        self._write_item(item)
        self._update_index(lambda items: [item if i.id == item_id else i for i in items])
        return item

    def rename(self, item_id: str, name: str) -> LibraryItem:
        if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME:
            raise ValueError(f"a library item's name is text of 1 to {MAX_NAME} characters")
        self.guard.check(name, "library item's name")
        item = replace(self.read_item(item_id), name=name)
        self._write_item(item)
        self._update_index(lambda items: [item if i.id == item_id else i for i in items])
        return item

    def _write_item(self, item: LibraryItem) -> None:
        data = encode(item.item_json())
        self.guard.check(data, "library item")
        atomic.write_file(self.folder(item.id) / ITEM_FILE, data, what="library item file", ops=self.ops)

    def delete_results(self, item_id: str) -> LibraryItem:
        """Keep the query, drop the results: results inside the library are
        deleted; results in a folder elsewhere are forgotten, not deleted
        (that folder is the user's)."""
        item = self.read_item(item_id)
        updated = replace(item, results="none", results_path=None)
        self._write_item(updated)
        if item.results == "inside":
            atomic.remove_folder(self.folder(item_id) / RESULT, ops=self.ops)
        updated = self._measured(updated)
        self._update_index(lambda items: [updated if i.id == item_id else i for i in items])
        return updated

    def delete(self, item_id: str) -> None:
        atomic.remove_folder(self.folder(item_id), ops=self.ops)
        self._update_index(lambda items: [i for i in items if i.id != item_id])

    def not_opened_since(self, days: int) -> list[LibraryItem]:
        """What "clean up" lists: items not opened (or, never opened, not
        saved) for ``days`` days."""
        cutoff = self._now() - timedelta(days=days)
        return [i for i in self.items() if (i.opened_at or i.saved_at) < cutoff]


def open_library(settings: Any, data_dir: Any, guard: KeyGuard, *, ops: atomic.Ops | None = None) -> Library:
    """The library at the settings' ``library_location``, or ``library``
    inside the data directory when none is set. The folder is created if
    needed. A location that is not a full path, or that cannot be created
    or used, is ``StoreError`` with a message the user can act on."""
    location = getattr(settings, "library_location", None)
    if location is None:
        root = Path(data_dir) / "library"
    else:
        if not isinstance(location, str) or not location or "\0" in location or not os.path.isabs(location):
            raise StoreError(
                f"The library location {str(location)!r} is not a full path to a folder. Choose a folder for the library "
                "in Settings.",
                path=location if isinstance(location, str) else None,
                code="missing",
            )
        root = Path(location)
    try:
        root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            raise NotADirectoryError(str(root))
        (root / "items").mkdir(exist_ok=True)
    except OSError as exc:
        raise StoreError(
            f"The library folder {root} could not be created or used ({atomic.reason(exc)}). Choose another folder for "
            "the library in Settings, or check that this one is reachable (a drive that is not connected, say).",
            path=root,
            code="write",
        ) from None
    return Library(root, guard, ops=ops)
