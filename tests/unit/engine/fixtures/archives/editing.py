"""Edit a saved result's files as a test (or a reproduction script) needs.

An archive keeps its coverage, failures and notices in ``ledger.jsonl`` and
each set's layout (segment encodings, dictionaries, the index of ranges,
fragments) at the end of its data file; the manifest lists every file with
its length and checksum. :class:`Edit` reads them into plain JSON values,
lets the caller change any of them, and writes them back with the
bookkeeping made to agree (the ledger's record counts in the manifest, and
the inventory's lengths and checksums), so that only the loader's deeper
checks can tell what changed::

    with Edit(folder) as e:
        e.manifest["sets"][0]["state"] = "data"
        e.ledger["partitions"].reverse()
        e.layout(0)["segments"][0]["columns"][2]["values"].reverse()

``e.ledger`` holds the lists ``intents``, ``partitions``, ``work`` (work
records written out in full: a request's ``get`` and an expectation's
``columns`` are lists again), ``failures`` and ``notices``: the shapes the
manifest held under ``coverage``, ``failures`` and ``notices`` before they
moved to the ledger. ``e.data(i)`` is set ``i``'s data file as a
``bytearray``, for changing bytes of its buffers in place.

It imports nothing from cendat: it writes what the format says, and so can
write what the loader must refuse.
"""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

MANIFEST = "manifest.json"
LEDGER = "ledger.jsonl"
TRAILER = struct.Struct("<QQ")
KINDS = (("intent", "intents"), ("partition", "partitions"), ("work", "work"), ("discovery", "discoveries"),
         ("witness", "witnesses"), ("failure", "failures"),
         ("notice", "notices"))
LISTS = (("request", "get"), ("expects", "columns"))


def _dumps(value) -> bytes:
    try:
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate: written escaped, as JSON allows
        return json.dumps(value, separators=(",", ":")).encode("utf-8")


def read_ledger(path: Path) -> dict:
    """The records of a ledger file by kind, column lists written out."""
    out = {plural: [] for _, plural in KINDS}
    lists = []
    plural = dict(KINDS)
    for line in path.read_bytes().splitlines():
        ((kind, value),) = json.loads(line).items()
        if kind == "columns":
            lists.append(value)
            continue
        if kind == "work":
            work = value.get("work") or {}
            for outer, key in LISTS:
                part = work.get(outer)
                if isinstance(part, dict) and isinstance(part.get(key), int) and not isinstance(part.get(key), bool):
                    part[key] = list(lists[part[key]])
        out[plural[kind]].append(value)
    return out


def ledger_bytes(ledger: dict) -> tuple:
    """``(the ledger file's bytes, the manifest's counts)``: each list of
    columns written once, before the first work record that uses it."""
    lines = []
    counts = {"column_lists": 0, "intents": 0, "partitions": 0, "work": 0, "discoveries": 0, "witnesses": 0, "failures": 0, "notices": 0}
    numbers: dict = {}
    for kind, plural in KINDS:
        for value in ledger[plural]:
            if kind == "work":
                value = json.loads(json.dumps(value))
                work = value.get("work") if isinstance(value, dict) else None
                for outer, key in LISTS:
                    part = work.get(outer) if isinstance(work, dict) else None
                    if isinstance(part, dict) and isinstance(part.get(key), list):
                        names = json.dumps(part[key])
                        if names not in numbers:
                            numbers[names] = len(numbers)
                            lines.append(_dumps({"columns": part[key]}))
                            counts["column_lists"] += 1
                        part[key] = numbers[names]
            lines.append(_dumps({kind: value}))
            counts[plural] += 1
    return b"".join(line + b"\n" for line in lines), counts


def split_data(data) -> tuple:
    """``(buffers, layout)`` of a data file: the bytes before its layout,
    and the layout as JSON."""
    offset, length = TRAILER.unpack(bytes(data[-TRAILER.size:]))
    return bytearray(data[:offset]), json.loads(bytes(data[offset:offset + length]))


def join_data(buffers, layout) -> bytes:
    """A data file from its buffers and its layout."""
    out = bytearray(buffers)
    out += b"\x00" * ((-len(out)) % 8)
    offset = len(out)
    text = _dumps(layout)
    out += text
    out += b"\x00" * ((-len(out)) % 8)
    out += TRAILER.pack(offset, len(text))
    return bytes(out)


def rehash(folder: Path, manifest: dict) -> None:
    """Make the inventory agree with the files as they are now."""
    for entry in manifest["files"]:
        path = folder / entry["path"]
        if path.is_file():
            data = path.read_bytes()
            entry.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())


class Edit:
    """The files of one archive, read for editing; :meth:`save` (or leaving
    the ``with`` block) writes back what was read."""

    def __init__(self, folder) -> None:
        self.folder = Path(folder)
        self.manifest = json.loads((self.folder / MANIFEST).read_text(encoding="utf-8"))
        self._ledger = None
        self._data: dict = {}
        self._layouts: dict = {}

    @property
    def ledger(self) -> dict:
        if self._ledger is None:
            self._ledger = read_ledger(self.folder / LEDGER)
        return self._ledger

    def _file(self, i: int) -> str:
        return self.manifest["sets"][i]["file"]

    def _split(self, i: int) -> None:
        if i not in self._data:
            self._data[i], self._layouts[i] = split_data((self.folder / self._file(i)).read_bytes())

    def data(self, i: int = 0) -> bytearray:
        """Set ``i``'s data file before its layout: its signature and
        buffers, at the offsets the layout gives."""
        self._split(i)
        return self._data[i]

    def layout(self, i: int = 0) -> dict:
        """Set ``i``'s layout."""
        self._split(i)
        return self._layouts[i]

    def save(self, *, counts: bool = True, rehash_files: bool = True) -> None:
        """Write back what was read. ``counts``: the manifest's ledger
        counts become the ledger's; ``rehash_files``: the inventory's
        lengths and checksums become the files'."""
        if self._ledger is not None:
            data, found = ledger_bytes(self._ledger)
            (self.folder / LEDGER).write_bytes(data)
            if counts:
                self.manifest["ledger"] = found
        for i in self._data:
            (self.folder / self._file(i)).write_bytes(join_data(self._data[i], self._layouts[i]))
        if rehash_files:
            rehash(self.folder, self.manifest)
        (self.folder / MANIFEST).write_text(json.dumps(self.manifest), encoding="utf-8")

    def __enter__(self) -> "Edit":
        return self

    def __exit__(self, kind, *rest) -> None:
        if kind is None:
            self.save()


def edit(folder, change, **kw) -> None:
    """Apply ``change(Edit)`` to the archive in ``folder`` and save it."""
    e = Edit(folder)
    change(e)
    e.save(**kw)
