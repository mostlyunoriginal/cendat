"""Edit a saved result's files as a test (or a reproduction script) needs.

An archive keeps its coverage, fragments, failures and notices in
``ledger.jsonl`` and each set's rows in blocks of its data file, with an index
of the blocks, an index of which rows are whose, and a trailer that leads to
both; the manifest lists every file with its length and checksum. :class:`Edit`
reads them into plain JSON values, lets the caller change any of them, and
writes them back with the bookkeeping made to agree (the sums inside a block,
the indexes, the ledger's record counts in the manifest, the inventory's
lengths and checksums, and the manifest's own sum), so that only the loader's deeper checks can tell what
changed::

    with Edit(folder) as e:
        e.manifest["sets"][0]["state"] = "data"
        e.ledger["partitions"].reverse()
        e.layout(0)["segments"][0]["columns"][2]["values"].reverse()

``e.layout(i)`` is set ``i``'s data file written out: ``segments``, each with
its ``n_rows`` and ``columns``; ``partitions`` and ``works``, the ids its index
names; ``ranges``, five numbers for each range of rows (the positions of its
partition and reply in those lists, its segment, first row and rows); and
``fragments``, each with its ``segment``. A column has its ``kind`` and what it
is stored as: ``dict`` (``values``, ``codes`` of ``item`` bytes), ``int``
(``data`` of ``item`` bytes) or ``text`` (``ends``, a null's with its high bit
set, and ``blob``, the text's bytes in hexadecimal). ``e.blocks(i)`` are the
file's blocks as ``bytearray``, for changing bytes in place: a block whose
columns were not changed is written from there, its sums made right.

``e.ledger`` holds the lists ``intents``, ``partitions``, ``work`` (work
records written out in full: a request's ``get`` and an expectation's
``columns`` are lists again), ``failures`` and ``notices``: the shapes the
manifest held under ``coverage``, ``failures`` and ``notices`` before they
moved to the ledger.

It imports nothing from cendat: it writes what the format says, and so can
write what the loader must refuse.
"""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from pathlib import Path

MANIFEST = "manifest.json"
LEDGER = "ledger.jsonl"
SIGNATURE = b"CENDAT\x00\x02"
#: One index in the trailer: its top page's offset, length, rows and SHA-256, its levels, its entries.
ROOT = struct.Struct("<QII32sQQ")
TRAILER = 2 * ROOT.size
KINDS = (("intent", "intents"), ("partition", "partitions"), ("work", "work"), ("discovery", "discoveries"),
         ("witness", "witnesses"), ("fragment", "fragments"), ("failure", "failures"),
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
    counts = {"column_lists": 0, "intents": 0, "partitions": 0, "work": 0, "discoveries": 0, "witnesses": 0, "fragments": 0, "failures": 0, "notices": 0}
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


# --------------------------------------------------------------------------
# Blocks
# --------------------------------------------------------------------------

HEAD = struct.Struct("<BBHIII")
TAIL = struct.Struct("<8sIIQII")
MARK = b"CDBLOCK\x01"
NULL = 1 << 31
SUM = 65536
KIND = {"dict": 1, "int": 2, "text": 3}


def _pad(n):
    return -n % 8


def _numbers(code, data) -> list:
    return list(struct.unpack(f"<{len(data) // struct.calcsize(code)}{code}", data))


def split_block(block) -> dict:
    """A block as ``{"n_rows", "columns"}``."""
    block = bytes(block)
    _mark, n_rows, width, at, _crc, _zero = TAIL.unpack(block[-TAIL.size:])
    columns = []
    start = 0
    for length in struct.unpack_from(f"<{width}I", block, at):
        kind, item, _flags, rows, n_values, size = HEAD.unpack_from(block, start)
        a = start + HEAD.size
        if kind == 1:
            ends = _numbers("I", block[a:a + 4 * n_values])
            text = block[a + 4 * n_values:a + 4 * n_values + size]
            values, before = [], 0
            for e in ends:
                values.append(None if e & NULL else text[before:e].decode())
                before = e & ~NULL
            a += 4 * n_values + size
            a += _pad(a - start)
            columns.append({"kind": "dict", "item": item, "values": values, "codes": list(_numbers("BH"[item - 1], block[a:a + item * rows]))})
        elif kind == 2:
            columns.append({"kind": "int", "item": item, "data": _numbers("i" if item == 4 else "q", block[a:a + item * rows])})
        else:
            columns.append({"kind": "text", "ends": _numbers("I", block[a:a + 4 * rows]),
                            "blob": block[a + 4 * rows:a + 4 * rows + size].hex()})
        start += length
    return {"n_rows": n_rows, "columns": columns}


def section_start(block, j) -> int:
    """Where column ``j``'s section begins in a block."""
    _mark, _n, width, at, _crc, _zero = TAIL.unpack(bytes(block[-TAIL.size:]))
    return sum(struct.unpack_from(f"<{width}I", bytes(block), at)[:j])


def _section(column, n_rows) -> bytes:
    kind = column["kind"]
    if kind == "dict":
        texts = [b"" if v is None else v.encode() for v in column["values"]]
        ends, at = [], 0
        for value, text in zip(column["values"], texts):
            at += len(text)
            ends.append(at | (NULL if value is None else 0))
        text, item = b"".join(texts), column["item"]
        body = struct.pack(f"<{len(ends)}I", *ends) + text
        body += bytes(_pad(len(body))) + struct.pack(f"<{len(column['codes'])}{'BH'[item - 1]}", *column["codes"])
        head = HEAD.pack(1, item, int(text.isascii()), n_rows, len(ends), len(text))
    elif kind == "int":
        item = column["item"]
        body = struct.pack(f"<{len(column['data'])}{'i' if item == 4 else 'q'}", *column["data"])
        head = HEAD.pack(2, item, 0, n_rows, 0, 0)
    else:
        text = bytes.fromhex(column["blob"])
        body = struct.pack(f"<{len(column['ends'])}I", *column["ends"]) + text
        head = HEAD.pack(3, 4, int(text.isascii()), n_rows, 0, len(text))
    return head + body + bytes(_pad(len(body)))


def _ended(sections: bytes, lengths, kinds: bytes, n_rows: int) -> bytes:
    """A block: its sections, and the directory and tail that go with them."""
    sums, start = [], 0
    for length in lengths:
        sums += [zlib.crc32(sections[a:min(start + length, a + SUM)]) for a in range(start, start + length, SUM)]
        start += length
    directory = struct.pack(f"<{len(lengths)}I", *lengths) + struct.pack(f"<{len(sums)}I", *sums) + kinds
    directory += bytes(_pad(len(directory)))
    return sections + directory + TAIL.pack(MARK, n_rows, len(lengths), len(sections), zlib.crc32(directory), 0)


def join_block(segment) -> bytes:
    """A block from its columns written out."""
    sections = [_section(c, segment["n_rows"]) for c in segment["columns"]]
    return _ended(b"".join(sections), list(map(len, sections)), bytes(KIND[c["kind"]] for c in segment["columns"]), segment["n_rows"])


def resummed(block) -> bytes:
    """A block whose sections were changed in place, its sums made right."""
    block = bytes(block)
    _mark, n_rows, width, at, _crc, _zero = TAIL.unpack(block[-TAIL.size:])
    lengths = struct.unpack_from(f"<{width}I", block, at)
    kinds = at + 4 * width + 4 * sum(-(-n // SUM) for n in lengths)
    return _ended(block[:at], lengths, block[kinds:kinds + width], n_rows)


# --------------------------------------------------------------------------
# A data file
# --------------------------------------------------------------------------


def _texts(cells) -> dict:
    blob, ends = b"", []
    for c in cells:
        blob += str(c).encode()
        ends.append(len(blob))
    return {"kind": "text", "ends": ends, "blob": blob.hex()}


def _cells(column) -> list:
    if column["kind"] == "dict":
        return [column["values"][c] for c in column["codes"]]
    if column["kind"] == "int":
        return [str(v) for v in column["data"]]
    blob, ends = bytes.fromhex(column["blob"]), [0, *column["ends"]]
    return [blob[a:b].decode() for a, b in zip(ends, ends[1:])]


def _entries(data, root) -> list:
    """The rows of an index of one page (the tests' archives are small)."""
    offset, length, _rows, _digest, height, _n = root
    assert height == 1, "an index of more than one page"
    return list(zip(*map(_cells, split_block(data[offset:offset + length])["columns"])))


def split_data(data, fragments=()) -> tuple:
    """``(blocks, layout)`` of a data file. ``fragments``: the ledger's records
    of those it holds."""
    blocks_root, places_root = ROOT.iter_unpack(bytes(data[-TRAILER:]))
    blocks = [bytearray(data[int(offset):int(offset) + int(length)]) for offset, length, _rows, _digest in _entries(data, blocks_root)]
    segments = [split_block(b) for b in blocks]
    partitions, works, ranges = [], [], []
    for partition, work, number, first, n in _entries(data, places_root):
        for table, name in ((partitions, partition), (works, work)):
            if name not in table:
                table.append(name)
        ranges += [partitions.index(partition), works.index(work), int(number), int(first), int(n)]
    at = len(blocks) - sum(f["blocks"] for f in fragments)
    layout = {"segments": segments[:at], "partitions": partitions, "works": works, "ranges": ranges, "fragments": []}
    for f in fragments:
        assert f["blocks"] == 1, "a fragment of more than one block"
        layout["fragments"].append({**{k: f[k] for k in ("id", "work", "partition", "columns")}, "segment": segments[at]})
        at += 1
    return blocks, layout


def _root(page, offset, n) -> tuple:
    return offset, len(page), n, hashlib.sha256(page).digest(), 1, n


def _name(table, k, other) -> str:
    return table[k] if 0 <= k < len(table) else other


def join_data(blocks, layout) -> bytes:
    """A data file of ``blocks``, its indexes and its trailer made for them."""
    out = bytearray(SIGNATURE)
    rows = []
    for block in blocks:
        rows.append((len(out), len(block), TAIL.unpack(block[-TAIL.size:])[1], hashlib.sha256(block).hexdigest()))
        out += block
    flat = layout["ranges"]
    places = [(_name(layout["partitions"], p, "p999999"), _name(layout["works"], w, "w999999"), s, first, n)
              for p, w, s, first, n in zip(*(flat[k::5] for k in range(5)))]
    roots = []
    for entries, width in ((rows, 4), (places, 5)):
        page = join_block({"n_rows": len(entries), "columns": [_texts(e[j] for e in entries) for j in range(width)]})
        roots.append(ROOT.pack(*_root(page, len(out), len(entries))))
        out += page
    return bytes(out + b"".join(roots))


def file_sum(name: str, data: bytes) -> str:
    """The inventory's sum of a file: of a data file, its trailer's."""
    return hashlib.sha256(data[-TRAILER:] if name.startswith("sets/") else data).hexdigest()


def manifest_sum(manifest: dict) -> str:
    """The sum a manifest holds of itself: of the rest of it, in ASCII, names
    in order, no spaces."""
    rest = {k: v for k, v in manifest.items() if k != "sum"}
    return hashlib.sha256(json.dumps(rest, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def write_manifest(folder, manifest: dict) -> None:
    """Write a changed manifest, its own sum made right."""
    manifest["sum"] = manifest_sum(manifest)
    (Path(folder) / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")


def rehash(folder: Path, manifest: dict) -> None:
    """Make the inventory agree with the files as they are now."""
    for entry in manifest["files"]:
        path = folder / entry["path"]
        if path.is_file():
            data = path.read_bytes()
            entry.update(bytes=len(data), sha256=file_sum(entry["path"], data))


class Edit:
    """The files of one archive, read for editing; :meth:`save` (or leaving
    the ``with`` block) writes back what was read."""

    def __init__(self, folder) -> None:
        self.folder = Path(folder)
        self.manifest = json.loads((self.folder / MANIFEST).read_text(encoding="utf-8"))
        self._ledger = None
        self._data: dict = {}
        self._layouts: dict = {}
        self._read: dict = {}

    @property
    def ledger(self) -> dict:
        if self._ledger is None:
            self._ledger = read_ledger(self.folder / LEDGER)
        return self._ledger

    def _file(self, i: int) -> str:
        return self.manifest["sets"][i]["file"]

    def _split(self, i: int) -> None:
        if i not in self._data:
            mine = [f for f in self.ledger["fragments"] if f["set"] == i]
            self._data[i], self._layouts[i] = split_data((self.folder / self._file(i)).read_bytes(), mine)
            self._read[i] = [json.dumps(s) for s in self._segments(i)]

    def _segments(self, i: int) -> list:
        layout = self._layouts[i]
        return [*layout["segments"], *(f["segment"] for f in layout["fragments"])]

    def blocks(self, i: int = 0) -> list:
        """Set ``i``'s blocks, those of its rows and then its fragments'."""
        self._split(i)
        return self._data[i]

    def layout(self, i: int = 0) -> dict:
        """Set ``i``'s data file, written out."""
        self._split(i)
        return self._layouts[i]

    def _written(self, i: int) -> bytes:
        """Set ``i``'s data file from its layout, and the ledger's records of
        its fragments."""
        read = dict(zip(self._read[i], self._data[i]))
        blocks = []
        for segment in self._segments(i):
            block = read.get(json.dumps(segment))
            blocks.append(join_block(segment) if block is None else resummed(block))
        rest = [f for f in self.ledger["fragments"] if f["set"] != i]
        mine = [{"set": i, **{k: f[k] for k in ("id", "work", "partition", "columns")}, "rows": f["segment"]["n_rows"], "blocks": 1}
                for f in self._layouts[i]["fragments"]]
        self.ledger["fragments"][:] = sorted(rest + mine, key=lambda f: f["set"])
        return join_data(blocks, self._layouts[i])

    def save(self, *, counts: bool = True, rehash_files: bool = True) -> None:
        """Write back what was read. ``counts``: the manifest's ledger
        counts become the ledger's; ``rehash_files``: the inventory's
        lengths and checksums become the files'."""
        for i in self._data:
            (self.folder / self._file(i)).write_bytes(self._written(i))
        if self._ledger is not None:
            data, found = ledger_bytes(self._ledger)
            (self.folder / LEDGER).write_bytes(data)
            if counts:
                self.manifest["ledger"] = found
        if rehash_files:
            rehash(self.folder, self.manifest)
        write_manifest(self.folder, self.manifest)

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
