"""Saving a result to a folder and loading it again.

:func:`load_result` and :func:`archive_info` are public (exported by
:mod:`cendat.engine`); a front end saves through ``Result.save``. The rest
of this module is internal to engines.

The loader checks consistency, not authenticity. In particular, a file
rewritten consistently to remove a conflict and all the evidence for it
cannot be distinguished from one in which it never occurred.

An archive is a folder::

    manifest.json        what a person (or :func:`archive_info`) wants
                         without reading data: the query, run identifiers
                         and times, the planner-policy and capability-map
                         versions (and the planner policy itself when it
                         is not its version's default), the resolution
                         evidence (what the resolver saw of each target and
                         the listings it made), how many records of each
                         kind the ledger holds, each set's columns, state
                         and counts (rows, segments, index ranges,
                         fragments and their rows, features), the totals,
                         and an inventory of the other files with their
                         lengths and SHA-256 sums. Its size does not grow
                         with the number of requests.
    ledger.jsonl         the coverage, failures and notices as a stream of
                         JSON objects, one per line, each with one field
                         naming its kind: ``intent``, ``partition`` (a
                         partition's coverage), ``work`` (a work record),
                         ``discovery``, ``witness`` (retired data addresses),
                         ``failure``, ``notice``, in that order; and
                         ``columns``, a list of column names, numbered from
                         0 in the order they appear, written before the
                         first work record that uses it: a work record's
                         ``request.get`` and ``expects.columns`` are the
                         number of their list, so a list is written once
    sets/0000.bin        one file per result set that holds rows or
                         fragments: an 8-byte signature; the column buffers
                         of its segments, as the store holds them, then its
                         index, then its fragments' buffers, each aligned to
                         8 bytes, little-endian; then, at the next multiple
                         of 8 bytes, the layout (a JSON object: each
                         segment's row count and column encodings, the
                         values of dictionary columns included; the
                         partition and reply ids the index names; where the
                         index buffer is; each fragment), padded to a
                         multiple of 8 bytes; then 16 bytes: the layout's
                         offset and length as unsigned 64-bit integers.
                         The index holds five unsigned 32-bit integers per
                         range of rows, in the set's row order: the
                         partition, the reply, the segment, the first row
                         and the number of rows (each a position in the
                         layout's lists)
    geometry/0000.jsonl  one file per set with boundaries: one feature per
                         line (identifier, bounds, GeoJSON text)
    app/NAME             a front end's own files (at most
                         :data:`MAX_APP_FILES`, :data:`MAX_APP_BYTES` in all;
                         names by :func:`app_name_problem`), listed in the
                         inventory and checked like every other file, never
                         interpreted, and never searched for a key: the
                         front end answers for what it puts there

Nothing else belongs in an archive folder.

**Versions.** The manifest's ``schema`` is the version of this whole format
(manifest fields, file layout, buffer encodings); this module writes
:data:`ARCHIVE_SCHEMA` (5: data witnesses across retries and the ledger in its own file, with the listings of
the walk of each target's geography as records of their own; each set's
layout at the end of its data file; and the ``app`` folder). A reader given
an archive whose schema is

* **equal** to its own reads it as written;
* **older** migrates the manifest one version at a time with the functions
  registered in :data:`ARCHIVE_MIGRATIONS` (``{version: function(manifest)
  -> manifest of version + 1}``), then reads it; an older schema with no
  registered migration is refused with ``file.malformed``. Schemas 1 through 4
  were written only by development versions (:data:`DEVELOPMENT_SCHEMAS`),
  never released: they are refused with a message that says so, and no
  migration is registered;
* **newer** refuses it with ``file.newer_schema``, reading nothing else.

Until the format is frozen for a release, a change to what is written
raises the schema number and adds the earlier number to the development
schemas, with no migration: nothing written under it was ever released.
From the frozen format on, every such change (beyond a field written only
when set that an older reader of the same schema may ignore no meaning of)
raises the number and registers a migration. Golden archives kept with the
tests (a complete result with boundaries; an incomplete one with a
fragment and an unresolved partition) are regenerated byte for byte by
their script, so an unintended change of format shows up as a difference.

**Writing** goes to a temporary sibling folder that is renamed into place
when complete. A result the loader would refuse (over one of the limits
below, or a geography cell that is not a code) is refused before anything
is published. ``overwrite=True`` replaces an existing folder only if it is
an archive beyond doubt (see :func:`is_archive_folder`: its manifest
parses in full and its inventory is exactly the files present, ``app/``
included); otherwise it refuses and leaves everything in place. The new
archive is written in full first; then the old one is renamed aside, the
new one renamed into place, and only then are the old one's own files
deleted one by one (anything else found in it leaves it in place as a
leftover). If the new one cannot be put in place, the old one is renamed
back; if that fails too it stays where it was set aside and the error
names it: the set-aside folder is never deleted on a failure. A path that
cannot name a folder (an embedded NUL character) is ``file.not_found``. A temporary or set-aside
sibling left by an interrupted save is ignored by :func:`load_result` and
reported by :func:`archive_info`, and by the "not found" error when the
archive itself is missing.

**Loading** treats the folder as untrusted. Every file is opened once,
without following a symbolic link (on systems that support it, each path
part is opened relative to its folder's handle, so no part can be swapped
for a link between a check and the open); its size, checksum, signature and
every bound are checked through that handle, and the bytes checked are the
bytes the result reads. Limits are enforced from the manifest before any
other file is read. Every encoding is validated completely before a set is
offered for reading, and so is the index: every range lies inside its
segment and names a leaf of the ledger, and the ranges of a segment cover
each of its rows exactly once. Nothing is executed. Every failure is a
:class:`~cendat.contracts.QueryFileError`, told apart by issue code:
``file.not_found`` (missing), ``file.damaged`` (a length, checksum,
signature, trailer, buffer, index range or count that does not match, an
unreadable file, a link or something that is not a plain file; and a
result whose ledger is not what its query owes or whose stored outcomes,
rows, fragments, columns or counts are not the ones its evidence gives),
``file.newer_schema``, ``query.too_large`` (over the limits), and
``file.malformed``, ``file.unknown_field`` or ``file.missing_field`` for a
manifest, a ledger record or a layout that cannot be read. An existing folder that :func:`save_result` will not replace is
``file.exists``.

**A saved result is evidence, not authority.** Loading computes what the
saved query owes from the query and the saved resolution evidence
(:func:`cendat.contracts.obligations`) and refuses, as ``file.damaged``, a
ledger that is not that computation, a split without its evidence, an
outcome that is not the one its work and rows give, intents that are not
the query's, a set's state, failures or counts other than those derived,
whatever the folder says twice or could compute disagreeing with itself (a
column's occurrence, which is computed from the order of the columns; a
fragment id held twice; a work record whose request and expectation do not
ask for its set's columns, whose settling attempt counted other rows, or
whose failure has another status than its attempt; a feature whose stored
bounds are not its rings'; features the rows do not use; a geography cell
that is not a code),
columns other than the query's, a fragment that is not a chunk on record,
and rows that do not fit their leaves (:func:`cendat.engine.ledger.result_problems`).
What is derived is not trusted: a set's state and the result's
completeness are computed from the coverage; ``n_rows``, ``n_features``,
``complete`` and each set's ``state`` are kept for :func:`archive_info` and
checked equal. A retry of a loaded result re-makes its plan from the query
(see the engine's retry). **Authenticity is not promised**: a careful,
self-consistent edit of values (a dictionary of identifiers reversed, say)
cannot be detected, and the loader does not try; it promises safety
(bounded work, nothing outside the folder, nothing executed, typed errors)
and internal consistency.
"""

from __future__ import annotations

import codecs
import contextlib
import dataclasses
import hashlib
import json
import mmap
import os
import re
import secrets
import stat
import struct
import sys
import threading
from array import array
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from cendat.contracts import (
    ArchiveInfo,
    Feature,
    Intent,
    Issue,
    PlanPolicy,
    QueryError,
    QueryFileError,
    RunStateError,
    load_document,
)
from cendat.contracts.coverage import Coverage, WorkRecord, failure_records, read_partition_coverage, read_work_record
from cendat.contracts.errors import clipped, describe_value, quoted, shown_text
from cendat.contracts.ids import FRAGMENT_ID_RE, PARTITION_ID_RE, RUN_ID_RE, WORK_ID_RE
from cendat.contracts.obligations import Resolution, read_resolution
from cendat.contracts.plan import read_policy
from cendat.contracts.query import MAX_TARGETS, read_issue, read_part, read_query_part
from cendat.contracts.result import MAX_GEOJSON_CHARS, read_column, read_failure
from cendat.contracts.coverage import read_witness
from cendat.contracts.scope_walk import read_discovery

from . import planner as P
from . import store
from .checks import lookup_columns
from .ledger import failure_status, result_problems
from .permit import aside, crossing, outside, step, stepped
from .store import (
    DICT_MAX,
    INT32_NULL,
    INT64_NULL,
    PACE_ROWS,
    BlockColumn,
    DictColumn,
    IntColumn,
    Pacer,
    Piece,
    Segment,
    Shared,
    StoredFragment,
    StoredResult,
    StoredSet,
    TextColumn,
    check_pacing,
    copy_rows,
    current_pacer,
    geography_problems,
    text_bytes,
    text_parts,
    unwrapped,
)

ARCHIVE_SCHEMA = 5
#: Migrations of older manifests: ``{version: function(manifest) ->
#: manifest of version + 1}``.
ARCHIVE_MIGRATIONS: dict = {}
#: Schemas written only by development versions, never released: refused
#: with a message that says so.
DEVELOPMENT_SCHEMAS = frozenset({1, 2, 3, 4})
ARCHIVE_KIND = "cendat-result"
MANIFEST = "manifest.json"
LEDGER = "ledger.jsonl"
SIGNATURE = b"CENDAT\x00\x01"
#: The end of a data file: the layout's offset and length.
TRAILER = struct.Struct("<QQ")

# --------------------------------------------------------------------------
# Limits. The loader refuses an archive past any of them (``query.too_large``)
# before it commits memory to it, and the writer refuses to publish one.
# --------------------------------------------------------------------------

#: The manifest is read whole and parsed. It holds what does not grow with
#: the number of requests (the resolution evidence grows with the listings
#: made), so this bound is generous.
MAX_MANIFEST_BYTES = 256 * 1024 * 1024
#: The ledger file is read whole, then record by record.
MAX_LEDGER_BYTES = 1024 * 1024 * 1024
#: One record of the ledger, parsed at once.
MAX_LEDGER_LINE = 16 * 1024 * 1024
#: The layout of one data file, parsed at once: it holds the dictionaries
#: of its dictionary columns.
MAX_LAYOUT_BYTES = 256 * 1024 * 1024
#: One data file and one geometry file per target, and a query has at most
#: ``MAX_TARGETS`` targets (the ledger file is apart).
MAX_FILES = 2 * MAX_TARGETS
#: The data files together. A loaded result holds them in memory (or maps
#: them). The files of a result are about the bytes it holds in memory
#: (its buffers, without the objects around them), so this is sixteen times
#: the default budget of retained bytes (1 GiB): it loads what a run with
#: that limit raised sixteen-fold can save, and every archive saved under
#: the earlier default of 4 GiB.
MAX_DATA_BYTES = 16 * 1024**3
#: The geometry files together: features are held in memory as text.
MAX_GEOMETRY_BYTES = 4 * 1024**3
#: One feature line, read and parsed at once: room for the longest GeoJSON
#: a feature may hold even if every character took six bytes once escaped
#: (so the writer can save any feature), and for its identifier and bounds.
MAX_GEOMETRY_LINE = 6 * MAX_GEOJSON_CHARS + 64 * 1024
#: Rows of every set and fragment together: ten times the default run
#: budget. Rows are backed by their buffers (a segment with no column holds
#: no row), and some reads keep a list with one entry per row.
MAX_ROWS = 500_000_000
#: Features of every set together: ten times the default run budget.
MAX_FEATURES = 10_000_000
#: The distinct values of a dictionary column, as the store makes them.
MAX_DICT_VALUES = DICT_MAX

#: The folder of a front end's own files, and the grammar of their names:
#: letters, digits, ``.``, ``_`` and ``-``, no leading dot, at most 64
#: characters (see :func:`app_name_problem`).
APP = "app"
_APP_NAME = r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}"
_APP_NAME_RE = re.compile(_APP_NAME)
#: At most this many files in ``app/``, and this many bytes in all.
MAX_APP_FILES = 16
MAX_APP_BYTES = 1024 * 1024
#: Names Windows reserves for devices, whatever follows a dot.
_RESERVED = frozenset({"CON", "PRN", "AUX", "NUL", *(f"COM{k}" for k in range(1, 10)), *(f"LPT{k}" for k in range(1, 10))})
_FILE_RE = re.compile(r"(sets/[0-9]{4,6}\.bin|geometry/[0-9]{4,6}\.jsonl|ledger\.jsonl|app/" + _APP_NAME + ")")
_ENTRY_RE = {"sets": re.compile(r"[0-9]{4,6}\.bin"), "geometry": re.compile(r"[0-9]{4,6}\.jsonl"), APP: _APP_NAME_RE}
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_ITEMSIZE = {"B": 1, "H": 2, "I": 4, "Q": 8, "i": 4, "q": 8}
_TOP = (
    "schema", "kind", "created_at", "query", "run_id", "parent_run_id", "started_at", "finished_at",
    "plan_digest", "catalog_generation", "policy_version", "capability_version", "resolution", "ledger",
    "sets", "n_rows", "n_features", "complete", "files",
)  # fmt: skip
#: Written only when set: the planner policy, when it is not the default
#: policy of its version.
_TOP_OPTIONAL = ("policy",)
#: The kinds of ledger record, in the order they are written (a list of
#: columns, ``columns``, may come anywhere before the record that uses it).
_LEDGER_KINDS = ("intent", "partition", "work", "discovery", "witness", "failure", "notice")
#: What the manifest counts of the ledger.
_LEDGER_COUNTS = ("column_lists", "intents", "partitions", "work", "discoveries", "witnesses", "failures", "notices")
_COUNT_OF = {"columns": "column_lists", "intent": "intents", "partition": "partitions", "work": "work", "discovery": "discoveries",
             "witness": "witnesses", "failure": "failures", "notice": "notices"}
#: Where a work record names a list of columns.
_LISTS = (("request", "get"), ("expects", "columns"))
_SET_FIELDS = ("target", "columns", "state", "n_rows", "file", "segments", "ranges", "fragments", "fragment_rows", "geometry")
_LAYOUT_FIELDS = ("segments", "partitions", "works", "ranges", "fragments")
_CHUNK = 1 << 20

# The file operations a save makes, looked up here when they are made, so a
# test can make one fail (a seam: nothing else replaces them).
_mkdir = os.mkdir
_rename = os.rename
_remove = os.remove
_rmdir = os.rmdir
_close_fd = outside(os.close)

# Opening without following links, relative to a folder's handle.
_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)  # a FIFO must not block the open
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FD = bool(_O_NOFOLLOW and _O_DIRECTORY) and os.open in os.supports_dir_fd


def _issue(code: str, message: str, value: Any = None, path: tuple = ()) -> Issue:
    return Issue(code=code, message=message, field="file", path=path, value=None if value is None else describe_value(value))


def _damaged(message: str, value: Any = None) -> QueryFileError:
    return QueryFileError(_issue("file.damaged", message, value))


def _malformed(message: str, path: tuple = (), value: Any = None) -> QueryFileError:
    return QueryFileError(_issue("file.malformed", message, value, path))


def _too_large(message: str, value: Any = None) -> QueryFileError:
    return QueryFileError(_issue("query.too_large", message, value))


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_time(value: Any, where: str) -> datetime:
    if not isinstance(value, str):
        raise _malformed(f"{where} is a time written as ISO 8601 text.", (where,), value)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _malformed(f"{where} is a time written as ISO 8601 text.", (where,), value) from None
    if parsed.utcoffset() is None:
        raise _malformed(f"{where} names its time zone.", (where,), value)
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError:  # year 1 with a positive offset, say: before the first UTC time there is
        raise _damaged(f"{where} is a time that cannot be expressed in UTC.", value) from None


def _count(value: Any, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _malformed(f"{where} is a non-negative whole number.", (where,), value)
    return value


def _fields(value: Any, where: tuple, required: tuple, optional: tuple = ()) -> dict:
    """``value`` as an object with exactly these fields."""
    if not isinstance(value, dict):
        raise _malformed(f"{'.'.join(map(str, where)) or 'The manifest'} is an object.", where)
    unknown = [k for k in value if k not in required and k not in optional]
    if unknown:
        raise QueryFileError(tuple(_issue("file.unknown_field", f"Unknown field {quoted(k)}.", k, where + (k,)) for k in unknown[:20]))
    missing = [k for k in required if k not in value]
    if missing:
        raise QueryFileError(tuple(_issue("file.missing_field", f"Missing field {quoted(k)}.", k, where + (k,)) for k in missing))
    return value


def _list(value: Any, where: tuple) -> list:
    if not isinstance(value, list):
        raise _malformed(f"{'.'.join(map(str, where))} is a list.", where)
    return value


def _json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------


class _Writer:
    """Lays out column buffers in one data file and records where each is,
    then the layout and the trailer (:meth:`finish`). With ``handle=None``
    it only counts, for the size estimate."""

    def __init__(self, handle: Any = None) -> None:
        self.handle = handle
        self.pos = 0
        self._write(SIGNATURE)

    def _write(self, data: Any) -> None:
        mv = memoryview(data).cast("B")
        if self.handle is not None:
            self.handle.write(mv)
        self.pos += mv.nbytes

    def _align(self) -> None:
        pad = (-self.pos) % 8
        if pad:
            self._write(b"\x00" * pad)

    def buffer(self, data: Any, typecode: Optional[str] = None) -> dict:
        self._align()
        offset = self.pos
        if typecode is not None and sys.byteorder != "little":  # pragma: no cover - little-endian targets
            data = array(typecode, data)
            data.byteswap()
        self._write(data)
        if typecode is None:
            return {"offset": offset, "length": memoryview(data).nbytes}
        return {"offset": offset, "type": typecode, "count": len(data)}

    def column(self, column: Any) -> dict:
        step()
        if isinstance(column, BlockColumn):
            return self._blocked_text(column)
        if isinstance(column, DictColumn):
            return {"kind": "dict", "values": list(column.values), "codes": self.buffer(column.codes, _typecode(column.codes))}
        if isinstance(column, IntColumn):
            return {"kind": "int", "data": self.buffer(column.data, _typecode(column.data))}
        if isinstance(column, TextColumn):
            return {
                "kind": "text",
                "wide": column.null_bit != (1 << 31),
                "ends": self.buffer(column.ends, _typecode(column.ends)),
                "blob": self.buffer(column.blob),
            }
        raise TypeError(f"cannot write a column of type {type(column).__name__}")

    def _blocked_text(self, column: BlockColumn) -> dict:
        """A column held as blocks, written as the one text column it reads
        as: its offsets, then its text, a block at a time (the same bytes as
        the :class:`TextColumn` they would make)."""
        blocks, j = column.blocks, column.j
        wide = text_bytes(blocks, j) >= (1 << 31) - 1
        code = "Q" if wide else "I"
        self._align()
        ends = {"offset": self.pos, "type": code, "count": len(column)}
        for offsets, _text in text_parts(blocks, j, wide):
            if sys.byteorder != "little":  # pragma: no cover - little-endian targets
                offsets.byteswap()
            self._write(offsets)
        self._align()
        blob = {"offset": self.pos, "length": 0}
        for _offsets, text in text_parts(blocks, j, wide):
            self._write(text)
            blob["length"] += text.nbytes
        return {"kind": "text", "wide": wide, "ends": ends, "blob": blob}

    def segment(self, segment: Segment) -> dict:
        return {"n_rows": segment.n_rows, "columns": [self.column(c) for c in segment.columns]}

    def finish(self, layout: dict) -> None:
        """Write the layout and the trailer that says where it is."""
        text = _json(layout)
        if len(text) > MAX_LAYOUT_BYTES:
            raise _too_large(f"A data file's layout would pass {MAX_LAYOUT_BYTES:,} bytes.", len(text))
        self._align()
        offset = self.pos
        self._write(text)
        self._align()
        self._write(TRAILER.pack(offset, len(text)))


def _typecode(buffer: Any) -> str:
    if isinstance(buffer, array):
        return buffer.typecode
    return memoryview(buffer).format


def _tiles(n_rows: int, pieces: list) -> bool:
    """Whether ``pieces`` (sorted by first row) hold every row of a segment
    of ``n_rows`` rows exactly once."""
    pos = 0
    for p in pieces:
        if p.first != pos:
            return False
        pos += p.n_rows
    return pos == n_rows


def _compacted(segment: Segment, pieces: list) -> Segment:
    """A sealed segment of only the rows ``pieces`` hold, in their order:
    for a segment some of whose rows no piece of the set holds (rows set
    aside by the rows check), or one still open. Read and encoded a
    bounded number of rows at a time (:func:`cendat.engine.store.copy_rows`)."""
    return copy_rows(segment, [(p.first, p.first + p.n_rows) for p in pieces])


def _set_layout(rows_set: StoredSet, writer: _Writer) -> tuple:
    """Write one set's segments, index and fragments; ``(counts for the
    manifest, layout)``. Each segment the set's pieces use is written once,
    whole when they hold all its rows exactly once, else only the rows they
    hold."""
    pieces = [p for p in rows_set.pieces if p.n_rows]
    groups: dict = {}
    for k, p in enumerate(pieces):
        groups.setdefault(id(p.segment), (p.segment, []))[1].append(k)
    placed = [None] * len(pieces)  # per piece: (segment number, first row)
    written = []
    for number, (segment, ks) in enumerate(groups.values()):
        ks.sort(key=lambda k: pieces[k].first)
        own = [pieces[k] for k in ks]
        if segment.sealed and _tiles(segment.n_rows, own):
            written.append(segment)
            for k in ks:
                placed[k] = (number, pieces[k].first)
        else:
            written.append(_compacted(segment, own))
            pos = 0
            for k in ks:
                placed[k] = (number, pos)
                pos += pieces[k].n_rows
    segments = [writer.segment(s) for s in written]
    partitions: dict = {}
    works: dict = {}
    flat = array("I")
    for p, (number, first) in zip(pieces, placed):
        flat.extend((partitions.setdefault(p.partition, len(partitions)), works.setdefault(p.work, len(works)), number, first,
                     p.n_rows))
    ranges = writer.buffer(flat, "I")
    fragments = [
        {
            "id": f.id,
            "work": f.work_id,
            "partition": f.partition,
            "columns": [c.to_json() for c in f.columns],
            "segment": writer.segment(f.segment),
        }
        for f in rows_set.fragments
    ]
    layout = {"segments": segments, "partitions": list(partitions), "works": list(works), "ranges": ranges,
              "fragments": fragments}
    writer.finish(layout)
    counts = {"segments": len(written), "ranges": len(pieces), "fragments": len(fragments),
              "fragment_rows": sum(f.n_rows for f in rows_set.fragments)}
    return counts, layout


def _feature_line(f: Any) -> bytes:
    record = {"geoid": f.geoid, "bounds": list(f.bounds), "geojson": f.geojson}
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"


def _feature_lines(result: StoredResult, i: int) -> Iterator[bytes]:
    """The save owns a read guard. Check close at each output step."""
    for feature in result.sets[i].geometry._held().values():
        result._check_open()
        line = _feature_line(feature)
        if len(line) > MAX_GEOMETRY_LINE:
            raise _too_large(f"A feature of set {i} is longer than an archive holds ({MAX_GEOMETRY_LINE:,} bytes).", len(line))
        yield line


def _ledger_records(result: StoredResult, emit: Any) -> dict:
    """Pass each line of the ledger file to ``emit``, one record at a time;
    returns how many records of each kind there are."""
    counts = dict.fromkeys(_LEDGER_COUNTS, 0)
    lists: dict = {}

    def line(kind: str, value: Any) -> None:
        counts[_COUNT_OF[kind]] += 1
        emit(_json({kind: value}) + b"\n")

    coverage = result.coverage
    for intent in coverage.intents:
        line("intent", intent.to_json())
    for pc in coverage.partitions:
        line("partition", pc.to_json())
    for record in coverage.work:
        document = record.to_json()
        work = document.get("work")
        for outer, key in _LISTS:
            part = work.get(outer) if isinstance(work, dict) else None
            if isinstance(part, dict) and isinstance(part.get(key), list):
                names = tuple(part[key])
                number = lists.get(names)
                if number is None:
                    number = lists[names] = len(lists)
                    line("columns", list(names))
                part[key] = number
        line("work", document)
    for discovery in coverage.discoveries:
        line("discovery", discovery.to_json())
    for witness in coverage.witnesses:
        line("witness", witness.to_json())
    for failure in result.failures:
        line("failure", failure.to_json())
    for notice in result.notices:
        line("notice", notice.to_json())
    return counts


class _LedgerFile:
    """Where the ledger's lines go: counted, and written and hashed when
    there is a file, within the loader's limits."""

    def __init__(self, handle: Any = None) -> None:
        self.handle = handle
        self.digest = hashlib.sha256()
        self.size = 0

    def __call__(self, line: bytes) -> None:
        self.size += len(line)
        if self.handle is None:
            step()  # only counted; what is written steps the pacer
            return
        if len(line) > MAX_LEDGER_LINE:
            raise _too_large(f"A record of this result's ledger is longer than an archive holds ({MAX_LEDGER_LINE:,} bytes).", len(line))
        if self.size > MAX_LEDGER_BYTES:
            raise _too_large(f"This result's ledger would pass {MAX_LEDGER_BYTES:,} bytes.", self.size)
        self.handle.write(line)
        self.digest.update(line)


def _manifest(result: StoredResult, ledger: dict, sets: list, files: list, created_at: datetime, *, estimate: bool = False) -> dict:
    return {
        "schema": ARCHIVE_SCHEMA,
        "kind": ARCHIVE_KIND,
        "created_at": _iso(created_at),
        "query": result.query.to_json(),
        "run_id": result.run_id,
        "parent_run_id": result.parent_run_id,
        "started_at": _iso(result.started_at),
        "finished_at": _iso(result.finished_at),
        "plan_digest": result.plan_digest,
        "catalog_generation": result.catalog_generation,
        "policy_version": result.policy_version,
        "capability_version": result.capability_version,
        **({"policy": result.policy.to_json()} if result.policy != PlanPolicy(version=result.policy_version) else {}),
        "resolution": (_resolution_of(result) if not estimate or isinstance(getattr(result, "resolution", None), Resolution)
                       else Resolution()).to_json(),
        "ledger": ledger,
        "sets": sets,
        "n_rows": sum(s.n_rows for s in result.sets),
        "n_features": sum(s.geometry.n_features for s in result.sets if s.geometry is not None),
        "complete": result.complete,
        "files": files,
    }


def _resolution_of(result: StoredResult) -> Resolution:
    resolution = getattr(result, "resolution", None)
    if not isinstance(resolution, Resolution):
        raise QueryFileError(_issue("file.malformed", "This result keeps no resolution evidence, so it cannot be saved: "
                                    "what its query owes could not be computed when it is loaded."))
    return resolution


_NO_DATA = {"segments": 0, "ranges": 0, "fragments": 0, "fragment_rows": 0}


def _set_entry(i: int, rows_set: StoredSet, counts: Optional[dict], data_file: Optional[str], geometry_file: Optional[str]) -> dict:
    counts = counts or _NO_DATA
    return {
        "target": i,
        "columns": None if rows_set.columns is None else [c.to_json() for c in rows_set.columns],
        "state": rows_set.state,
        "n_rows": rows_set.n_rows,
        "file": data_file,
        "segments": counts["segments"],
        "ranges": counts["ranges"],
        "fragments": counts["fragments"],
        "fragment_rows": counts["fragment_rows"],
        "geometry": None
        if rows_set.geometry is None
        else {"file": geometry_file, "features": rows_set.geometry.n_features},
    }


def _has_data(rows_set: StoredSet) -> bool:
    return any(p.n_rows for p in rows_set.pieces) or bool(rows_set.fragments)


def estimate_archive_bytes(result: StoredResult) -> int:
    """The size an archive of ``result`` would take, before anything is
    written: data files and the ledger exactly, the manifest closely."""
    with result._reading():  # a concurrent close cannot release the rows mid-way
        return _estimate(result)


def _estimate(result: StoredResult) -> int:
    sink = _LedgerFile()
    ledger = _ledger_records(result, sink)
    total = sink.size
    files = [{"path": LEDGER, "bytes": sink.size, "sha256": "0" * 64}]
    sets = []
    for i, s in enumerate(result.sets):
        counts = None
        data_file = geometry_file = None
        if _has_data(s):
            writer = _Writer()
            counts, _layout = _set_layout(s, writer)
            total += writer.pos
            data_file = f"sets/{i:04d}.bin"
            files.append({"path": data_file, "bytes": writer.pos, "sha256": "0" * 64})
        if s.geometry is not None:
            geometry_file = f"geometry/{i:04d}.jsonl"
            # A size estimate is one answer under the original guard.
            size = sum(len(_feature_line(f)) for f in stepped(s.geometry._held().values(), 4))
            total += size
            files.append({"path": geometry_file, "bytes": size, "sha256": "0" * 64})
        sets.append(_set_entry(i, s, counts, data_file, geometry_file))
    manifest = _manifest(result, ledger, sets, files, datetime.now(timezone.utc), estimate=True)
    return total + len(_json(manifest))


@contextlib.contextmanager
def _written(path: Path) -> Iterator[Any]:
    """``path`` opened to be written; it is opened and closed outside the
    permit."""
    with aside():
        handle = open(path, "wb")  # noqa: SIM115 - closed below
    try:
        yield handle
    finally:
        with aside():
            handle.close()


def _write_file(path: Path, chunks: Any) -> tuple:
    """Write ``chunks`` to ``path``; during a paced save each write is a
    step of the pacer (:class:`_PacedFile`)."""
    pacer = current_pacer()
    digest = hashlib.sha256()
    size = 0
    with _written(path) as f:
        out = f if pacer is None else _PacedFile(f, pacer)
        for chunk in chunks:
            out.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        out.flush()
        _to_disk(f)
    return size, digest.hexdigest()


#: The most bytes a paced writer hands the file at once (a step).
_PACE_BYTES = 1 << 20


def _to_disk(handle: Any) -> None:
    """Everything written to ``handle`` is on the disk."""
    with aside():
        handle.flush()
        os.fsync(handle.fileno())


class _PacedFile:
    """A file being written for a paced save: at most :data:`_PACE_BYTES` are
    taken at a time, a step of the pacer after each (its bytes counted).
    Small writes are gathered, and the file is written outside the engine's
    permit (:mod:`cendat.engine.permit`): how long a disk takes is bounded by
    nothing here. :meth:`flush` writes what is left."""

    def __init__(self, handle: Any, pacer: Pacer) -> None:
        self.handle = handle
        self.pacer = pacer
        self._gathered = bytearray()

    def flush(self) -> None:
        if self._gathered:
            gathered, self._gathered = self._gathered, bytearray()
            with aside():
                crossing("a file")
                self.handle.write(gathered)

    def write(self, data: Any) -> None:
        view = memoryview(data).cast("B")
        for k in range(0, view.nbytes, _PACE_BYTES):
            part = view[k:k + _PACE_BYTES]
            self._gathered += part
            if len(self._gathered) >= _PACE_BYTES:
                self.flush()
            self.pacer.step(part.nbytes)


class _HashingFile:
    def __init__(self, handle: Any) -> None:
        self.handle = handle
        self.digest = hashlib.sha256()

    def write(self, data: Any) -> None:
        self.handle.write(data)
        self.digest.update(data)


def save_result(result: StoredResult, folder: Any, *, overwrite: bool = False, created_at: Optional[datetime] = None,
                app_files: Optional[Mapping] = None, cancel: Any = None, progress: Any = None) -> ArchiveInfo:
    """Write ``result`` to ``folder`` (see the module docstring).

    **Cancel and progress.** ``cancel`` (anything with ``cancelled``) is
    checked between steps of the work until the new archive is moved into
    place: while the rows are checked, every :data:`~.store.PACE_ROWS` rows,
    and while files are written, every 1 MiB; a cancel raises
    ``OperationCancelled``, and the folder is left exactly as it was (the
    temporary folder is removed; an existing archive is not replaced).
    ``progress(done, total)`` is called on the calling thread at most about
    20 times a second, and once at the end with ``done == total``. The unit
    is bytes: ``total`` is twice the archive's estimated size
    (:func:`estimate_archive_bytes`), one share counted as the rows are
    checked before anything is written, the other as the files are
    written. An exception from ``progress`` ends the save as a cancel does
    and is raised as it was.

    Features are written one at a time. Closing the result stops the next
    feature with ``RunStateError`` and discards the unfinished archive.

    ``created_at`` (a UTC time) is the time the manifest records, now by
    default; a fixed time makes the archive byte-stable for golden tests.

    ``app_files`` (``{name: bytes}``) are a front end's own files, written
    to the folder's ``app/`` and listed in the inventory with their lengths
    and checksums like every other file; they are never read or
    interpreted by the library, and **nothing in them is searched for a
    key**: the caller is responsible for what it puts there. Names follow
    :func:`app_name_problem`; at most :data:`MAX_APP_FILES` files and
    :data:`MAX_APP_BYTES` bytes in all (``query.bad_value`` or
    ``query.too_large`` otherwise, before anything is written). They are
    read back with :func:`read_app_files`.

    An existing folder raises ``QueryFileError`` (``file.exists``) unless
    ``overwrite``; with ``overwrite`` it is replaced only if
    :func:`is_archive_folder` recognises it, and is otherwise refused with
    the same code and left untouched. A result past the loader's limits is
    refused (``query.too_large``) and nothing is published.

    **Replacing.** The new archive is written beside the old one; the old
    one is then moved aside, the new one moved into place, and only then
    are the old one's files deleted. If the new one cannot be put in place
    the old one is moved back; if that fails too it is left where it was
    moved to, and the error (``file.damaged``) names that folder (its whole
    path is the error's ``aside`` attribute). At no
    moment after this function returns or raises is the old result lost
    without the new one in its place: the folder set aside is never
    deleted on a failure. A failure to write is ``QueryFileError``
    (``file.damaged``), never a bare ``OSError``."""
    if created_at is not None and (not isinstance(created_at, datetime) or created_at.utcoffset() is None
                                   or created_at.utcoffset().total_seconds() != 0):
        raise ValueError("created_at is a UTC datetime")
    apps = _app_files_arg(app_files)
    check_pacing(cancel, progress)
    with unwrapped(), result._reading():  # a concurrent close cannot release the rows mid-way
        return _save(result, folder, overwrite, created_at, apps, Pacer(cancel, progress, 0, "save"))


def app_name_problem(name: Any) -> Optional[str]:
    """Why ``name`` cannot name a front end's file in a saved result, or
    None: letters, digits, ``.``, ``_`` and ``-`` (ASCII), no leading dot,
    at most 64 characters, not ending in a dot, and not a name Windows
    keeps for a device (``CON``, ``NUL``, ``COM1`` ... with any
    extension)."""
    if not isinstance(name, str) or _APP_NAME_RE.fullmatch(name) is None:
        return "a name of letters, digits, '.', '_' and '-', not beginning with a dot, of at most 64 characters"
    if name.endswith("."):
        return "a name that does not end with a dot"
    if name.split(".")[0].upper() in _RESERVED:
        return "a name that is not one Windows keeps for a device"
    return None


def _app_files_arg(app_files: Any) -> dict:
    """``app_files`` checked: ``{name: bytes}``, names unique ignoring case
    (as Windows and macOS compare them)."""
    if app_files is None:
        return {}
    if not isinstance(app_files, Mapping):
        raise QueryError(Issue(code="query.bad_value", field="file", path=("app_files",), message="app_files is a mapping of names to bytes.",
                               value=describe_value(type(app_files).__name__)))
    out: dict = {}
    folded: set = set()
    total = 0
    for name, data in app_files.items():
        problem = app_name_problem(name)
        if problem is not None:
            raise QueryError(Issue(code="query.bad_value", field="file", path=("app_files",), message=f"A front end's file needs {problem}.",
                                   value=describe_value(name)))
        if name.lower() in folded:
            raise QueryError(Issue(code="query.bad_value", field="file", path=("app_files",),
                                   message="Two of the front end's files have names that differ only in case.", value=describe_value(name)))
        folded.add(name.lower())
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise QueryError(Issue(code="query.bad_value", field="file", path=("app_files",), message="A front end's file is bytes.",
                                   value=describe_value(type(data).__name__)))
        data = bytes(data)
        total += len(data)
        out[name] = data
        if len(out) > MAX_APP_FILES:
            raise QueryError(Issue(code="query.too_large", field="file", path=("app_files",),
                                   message=f"A saved result holds at most {MAX_APP_FILES} of a front end's files.", value=str(len(out))))
    if total > MAX_APP_BYTES:
        raise QueryError(Issue(code="query.too_large", field="file", path=("app_files",),
                               message=f"A front end's files hold at most {MAX_APP_BYTES:,} bytes in all.", value=str(total)))
    return out


def _check_publishable(result: StoredResult) -> None:
    rows = sum(s.n_rows + sum(f.n_rows for f in s.fragments) for s in result.sets)
    if rows > MAX_ROWS:
        raise _too_large(f"This result has more rows than an archive holds ({MAX_ROWS:,}).", rows)
    features = sum(s.geometry.n_features for s in result.sets if s.geometry is not None)
    if features > MAX_FEATURES:
        raise _too_large(f"This result has more features than an archive holds ({MAX_FEATURES:,}).", features)
    n_files = sum((1 if _has_data(s) else 0) + (1 if s.geometry is not None else 0) for s in result.sets)
    if n_files > MAX_FILES:
        raise _too_large(f"This result needs more files than an archive holds ({MAX_FILES:,}).", n_files)
    for i, s in enumerate(result.sets):
        problem = _geography_problem(s)
        if problem is not None:
            raise QueryFileError(_issue("file.malformed", f"Set {i} cannot be saved, because it would not load: {clipped(problem)}."))


def _write_error(what: str, exc: BaseException, path: Any) -> QueryFileError:
    return QueryFileError(_issue("file.damaged", f"{what} ({type(exc).__name__}).", str(path)))


def _save_pacer(result: StoredResult, pacer: Pacer) -> None:
    """Size the save's work for ``pacer``: twice the archive's estimated
    bytes, one share for checking the rows (each geography cell read
    counts its share), the other for writing."""
    estimate = _estimate(result)
    reads = 0
    for s in result.sets:
        geo = sum(1 for c in s.columns or () if c.role == "geography")
        reads += geo * (s.n_rows + sum(f.n_rows for f in s.fragments))
    pacer.total = 2 * estimate
    pacer.row_weight = estimate / reads if reads else 0.0
    pacer.start()


def _save(result: StoredResult, folder: Any, overwrite: bool, created_at: Optional[datetime] = None,
          app_files: Optional[dict] = None, pacer: Optional[Pacer] = None) -> ArchiveInfo:
    target = _folder_path(folder)
    parent = target.parent
    with aside():
        there, exists = parent.is_dir(), os.path.lexists(target)
    if not there:
        raise QueryFileError(_issue("file.not_found", "The folder to save in does not exist.", str(parent)))
    if exists and not overwrite:
        raise QueryFileError(_issue("file.exists", "The archive folder already exists; pass overwrite=True to replace it.", str(target)))
    old_entries = None
    if exists:
        old_entries = is_archive_folder(target, entries=True)
        if old_entries is None:
            raise QueryFileError(
                _issue(
                    "file.exists",
                    "Only a cendat result archive can be replaced; this path holds something else and was left as it is.",
                    str(target),
                )
            )
    pacer = pacer or Pacer()
    with pacer.installed():
        return _save_paced(result, target, exists, old_entries, created_at, app_files, pacer)


def _save_paced(result: StoredResult, target: Path, exists: bool, old_entries: Any, created_at: Optional[datetime],
                app_files: Optional[dict], pacer: Pacer) -> ArchiveInfo:
    parent = target.parent
    _save_pacer(result, pacer)
    _check_publishable(result)
    pacer.done = pacer.total / 2
    token = secrets.token_hex(4)
    tmp = parent / f".{target.name}.tmp-{token}"
    try:
        with aside():
            _mkdir(tmp)
    except OSError as exc:
        raise _write_error("The folder to write the archive in could not be made", exc, tmp) from None
    try:
        try:
            _write_archive(result, tmp, created_at, app_files or {}, pacer)
        except OSError as exc:
            raise _write_error("The archive could not be written", exc, target) from None
        pacer.step()  # the last moment a cancel is seen: the archive is put in place next
        if exists:
            _replace(tmp, target, parent / f".{target.name}.old-{token}", old_entries)
        else:
            try:
                with aside():
                    _rename(tmp, target)
            except OSError:
                raise QueryFileError(_issue("file.exists", "The archive folder appeared while saving; nothing was replaced.", str(target))) from None
    except BaseException:
        _remove_archive(tmp, None)
        raise
    info = archive_info(target)
    pacer.finish()
    return info


@outside
def _replace(tmp: Path, target: Path, old: Path, old_entries: list) -> None:
    """Put the new archive ``tmp`` in the place of the old one at
    ``target``: the old one moved aside to ``old``, the new one moved in,
    then the old one's files deleted. A failure leaves the old archive at
    ``target`` (moved back) or, if it cannot be moved back, at ``old``,
    which the error names; ``old`` is never deleted on a failure."""
    try:
        _rename(target, old)
    except OSError as exc:
        raise _write_error("The archive could not be replaced: the old one could not be moved aside, and is unchanged",
                           exc, target) from None
    try:
        _rename(tmp, target)
    except BaseException as exc:
        try:
            _rename(old, target)
        except BaseException:
            # A message keeps no long text a caller gave (the folder's name
            # is one): it names the folder by what this save chose, beside
            # the path the caller passed; the whole path is the error's
            # ``aside``.
            error = QueryFileError(_issue(
                "file.damaged",
                f"The archive could not be replaced ({type(exc).__name__}), and the old one could not be moved back: "
                f"it is now beside where it was, in the folder named '.', the archive folder's name and "
                f"{quoted(_aside_suffix(old))}. Nothing was deleted.",
                old.name,
            ))
            error.aside = str(old)
            raise error from None
        if not isinstance(exc, OSError):
            raise
        raise _write_error("The archive could not be replaced: the new one could not be put in place; "
                           "the old one is back where it was", exc, target) from None
    _remove_archive(old, old_entries)  # what cannot be deleted stays, reported as a leftover


def _aside_suffix(old: Path) -> str:
    """The end of a set-aside folder's name that a save chose:
    ``.old-`` and its token."""
    return old.name[old.name.rindex(".old-"):]


def _write_archive(result: StoredResult, tmp: Path, created_at: Optional[datetime], app_files: dict,
                   pacer: Optional[Pacer] = None) -> None:
    """Write every file of the archive into the folder ``tmp``; each write
    a step of ``pacer`` (by default the save's, :func:`current_pacer`)."""
    pacer = pacer or current_pacer() or Pacer()
    with aside():
        _mkdir(tmp / "sets")
        _mkdir(tmp / "geometry")
    with _written(tmp / LEDGER) as handle:
        paced = _PacedFile(handle, pacer)
        sink = _LedgerFile(paced)
        ledger = _ledger_records(result, sink)
        paced.flush()
        _to_disk(handle)
    files = [{"path": LEDGER, "bytes": sink.size, "sha256": sink.digest.hexdigest()}]
    sets = []
    data_bytes = geometry_bytes = 0
    for i, s in enumerate(result.sets):
        counts = None
        data_file = geometry_file = None
        if _has_data(s):
            data_file = f"sets/{i:04d}.bin"
            with _written(tmp / data_file) as handle:
                paced = _PacedFile(handle, pacer)
                hashing = _HashingFile(paced)
                writer = _Writer(hashing)
                counts, _layout = _set_layout(s, writer)
                paced.flush()
                _to_disk(handle)
            data_bytes += writer.pos
            if data_bytes > MAX_DATA_BYTES:
                raise _too_large(f"This result's data files would pass {MAX_DATA_BYTES:,} bytes.", data_bytes)
            files.append({"path": data_file, "bytes": writer.pos, "sha256": hashing.digest.hexdigest()})
        if s.geometry is not None:
            geometry_file = f"geometry/{i:04d}.jsonl"
            size, digest = _write_file(tmp / geometry_file, _feature_lines(result, i))
            geometry_bytes += size
            if geometry_bytes > MAX_GEOMETRY_BYTES:
                raise _too_large(f"This result's boundaries would pass {MAX_GEOMETRY_BYTES:,} bytes.", geometry_bytes)
            files.append({"path": geometry_file, "bytes": size, "sha256": digest})
        sets.append(_set_entry(i, s, counts, data_file, geometry_file))
    if app_files:
        with aside():
            _mkdir(tmp / APP)
        for name, data in app_files.items():
            size, digest = _write_file(tmp / APP / name, [data])
            files.append({"path": f"{APP}/{name}", "bytes": size, "sha256": digest})
    manifest = _manifest(result, ledger, sets, files, created_at or datetime.now(timezone.utc))
    text = _json(manifest)
    if len(text) > MAX_MANIFEST_BYTES:
        raise _too_large(f"This result's manifest would pass {MAX_MANIFEST_BYTES:,} bytes.", len(text))
    _write_file(tmp / MANIFEST, [text])


@outside
def is_archive_folder(path: Any, *, entries: bool = False) -> Any:
    """Whether ``path`` is recognisably a result archive, the test
    ``overwrite=True`` applies before replacing a folder.

    It is when it is a folder (not a link) holding a ``manifest.json`` (a
    plain file within the manifest limit) of this format's kind and schema
    that parses in full, as the loader reads it, and nothing that the
    archive format does not itself create: besides the manifest, only a
    plain file ``ledger.jsonl`` and the folders ``sets``, ``geometry`` and
    ``app`` (not links), holding only plain files named ``NNNN.bin``,
    ``NNNN.jsonl`` and front-end names (:func:`app_name_problem`), exactly
    the files its inventory lists: a file under ``app/`` it does not list
    makes the folder not an archive, as any stray file does. The other files
    are not read and their checksums are not verified: an archive whose
    ledger or data files were damaged can still be replaced; one whose
    manifest cannot be read, or lists other files than those present,
    cannot.

    With ``entries=True`` the answer is the list of the archive's own paths
    (files first, then its two folders), or None when it is not one.
    """
    root = Path(os.fspath(path))
    try:
        if not stat.S_ISDIR(os.lstat(root).st_mode):
            return None if entries else False
        names = os.listdir(root)
        found: list = []
        folders: list = []
        for name in names:
            info = os.lstat(root / name)
            if name == MANIFEST and stat.S_ISREG(info.st_mode) and info.st_size <= MAX_MANIFEST_BYTES:
                found.append(MANIFEST)
            elif name == LEDGER and stat.S_ISREG(info.st_mode):
                found.append(LEDGER)
            elif name in _ENTRY_RE and stat.S_ISDIR(info.st_mode):
                folders.append(name)
                for child in os.listdir(root / name):
                    if _ENTRY_RE[name].fullmatch(child) is None or not stat.S_ISREG(os.lstat(root / name / child).st_mode):
                        return None if entries else False
                    found.append(f"{name}/{child}")
            else:
                return None if entries else False
        if MANIFEST not in found:
            return None if entries else False
        with open(root / MANIFEST, "rb") as f:
            data = f.read(MAX_MANIFEST_BYTES + 1)
        document = load_document(data, limit_bytes=MAX_MANIFEST_BYTES, what="archive manifest")
        schema = document.get("schema")
        if document.get("kind") != ARCHIVE_KIND or not isinstance(schema, int) or isinstance(schema, bool) or schema != ARCHIVE_SCHEMA:
            return None if entries else False
        # The whole manifest must read, and its inventory be exactly the
        # files present: nothing it does not list is ever removed.
        manifest = _parse_manifest(_fields(document, (), _TOP, _TOP_OPTIONAL))
    except (OSError, QueryError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, RecursionError):
        return None if entries else False
    if set(manifest.known) != {name for name in found if name != MANIFEST}:
        return None if entries else False
    return found + folders if entries else True


@outside
def _remove_archive(folder: Path, known: Optional[list]) -> None:
    """Delete an archive folder's own files, one by one, then its folders.
    ``known`` lists them (from :func:`is_archive_folder`); None means "the
    archive-shaped files found now" (for a temporary folder this save made).
    Nothing else is ever deleted: a folder that still holds anything is left
    in place, and reported as a leftover."""
    if known is None:
        known = is_archive_folder(folder, entries=True)
        if known is None:
            known = []
            for name in (MANIFEST, LEDGER, *(f"{d}/{c}" for d in _ENTRY_RE for c in _safe_listdir(folder / d) if _ENTRY_RE[d].fullmatch(c))):
                known.append(name)
            known += list(_ENTRY_RE)
    for name in sorted(known, key=lambda n: (n in _ENTRY_RE, n)):
        target = folder / name
        try:
            if name in _ENTRY_RE:
                _rmdir(target)
            elif stat.S_ISREG(os.lstat(target).st_mode):
                _remove(target)
        except OSError:
            pass
    try:
        _rmdir(folder)
    except OSError:
        pass


def _safe_listdir(path: Path) -> list:
    try:
        return os.listdir(path)
    except OSError:
        return []


# --------------------------------------------------------------------------
# Opening files from an untrusted folder
# --------------------------------------------------------------------------


def _leftovers(folder: Path) -> tuple:
    pattern = re.compile(r"\." + re.escape(folder.name) + r"\.(tmp|old)-[0-9a-f]+")
    try:
        names = sorted(os.listdir(folder.parent))
    except OSError:
        return ()
    return tuple(str(folder.parent / n) for n in names if pattern.fullmatch(n))


def _folder_path(folder: Any) -> Path:
    """``folder`` as an absolute path, or ``QueryFileError``
    (``file.not_found``) when it cannot name a folder (the wrong type, an
    embedded NUL character), as :func:`~cendat.contracts.load_query` does."""
    try:
        text = os.fsdecode(os.fspath(folder))
    except (TypeError, ValueError, UnicodeError):
        raise QueryFileError(_issue("file.not_found", "An archive's path is text or a path.", type(folder).__name__)) from None
    if not text or "\0" in text:
        raise QueryFileError(_issue("file.not_found", "This path cannot name a folder.", text))
    return Path(text).absolute()


@outside
def _check_folder(folder: Any) -> Path:
    path = _folder_path(folder)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        left = _leftovers(path)
        issues = [_issue("file.not_found", "There is no archive at this path." + (
            f" An interrupted save left {len(left)} folder(s) beside it; one may hold the archive." if left else ""), str(path))]
        issues += [
            _issue("file.not_found", "A folder an interrupted save left beside the missing archive.", os.path.basename(x), ("leftovers", k))
            for k, x in enumerate(left)
        ]
        raise QueryFileError(tuple(issues)) from None
    except OSError:
        raise QueryFileError(_issue("file.not_found", "The archive's path cannot be read.", str(path))) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise QueryFileError(_issue("file.not_found", "An archive is a folder, not a file or a link.", str(path)))
    return path


class _Folder:
    """An archive folder opened for reading. Where the system allows, it
    holds a handle on the folder and opens every path part relative to its
    parent's handle without following links, so nothing can be swapped in
    between a check and an open. Elsewhere (Windows) each part is checked
    with ``lstat`` and the opened file is compared with what was checked."""

    @outside
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: Optional[int] = None
        if _DIR_FD:
            try:
                self.fd = os.open(path, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
            except FileNotFoundError:
                raise QueryFileError(_issue("file.not_found", "There is no archive at this path.", str(path))) from None
            except OSError:
                raise QueryFileError(_issue("file.not_found", "An archive is a folder, not a file or a link.", str(path))) from None

    @outside
    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self) -> "_Folder":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @outside
    def open(self, relative: str) -> tuple:
        """``(file descriptor, stat)`` of a plain file of the folder, opened
        once and checked through its handle."""
        parts = relative.split("/")
        try:
            fd = self._open_at(parts) if self.fd is not None else self._open_by_path(parts)
        except FileNotFoundError:
            raise QueryFileError(_issue("file.not_found", f"{shown_text(relative)} is missing from the archive.", relative)) from None
        except OSError:
            raise _damaged(f"{shown_text(relative)} cannot be opened as a plain file of the archive (a link, a folder, or unreadable).", relative) from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise _damaged(f"{shown_text(relative)} is not a plain file.", relative)
        except BaseException:
            os.close(fd)
            raise
        return fd, info

    def _open_at(self, parts: list) -> int:
        opened: list = []
        try:
            parent = self.fd
            for part in parts[:-1]:
                parent = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=parent)
                opened.append(parent)
            return os.open(parts[-1], os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC | _O_BINARY, dir_fd=parent)
        finally:
            for fd in opened:
                os.close(fd)

    def _open_by_path(self, parts: list) -> int:
        path = self.path
        info = None
        for part in parts:
            path = path / part
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                raise OSError("a symbolic link")
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a plain file")
        fd = os.open(path, os.O_RDONLY | _O_BINARY | _O_NOFOLLOW | _O_NONBLOCK)
        opened = os.fstat(fd)
        if _same_file_known(info, opened) and opened.st_ino != info.st_ino:
            os.close(fd)
            raise OSError("the file changed while it was opened")
        return fd


def _same_file_known(a: Any, b: Any) -> bool:
    """Whether two stat results carry comparable file identifiers: both
    nonzero and 64-bit (some file systems give ``stat`` a 128-bit
    identifier that ``fstat`` reports differently)."""
    return 0 < a.st_ino < 2**64 and 0 < b.st_ino < 2**64


#: The most bytes read from a file in one call while a load is paced.
_READ_STEP = 8 << 20


def _read_fd(fd: int, size: int, relative: str) -> bytearray:
    """Exactly ``size`` bytes from ``fd``, refusing a file that is shorter
    or longer than that now (it changed after it was measured). During a
    paced load (:class:`~.store.Pacer`) it reads at most :data:`_READ_STEP`
    bytes at a time, a step after each, counting the bytes."""
    buffer = bytearray(size)
    view = memoryview(buffer)
    pacer = current_pacer()
    with aside():
        crossing("the opening of a file")
        opened = os.fdopen(fd, "rb", buffering=0, closefd=False)
    with opened as f:
        pos = 0
        while pos < size:
            with aside():
                crossing("a file")
                got = f.readinto(view[pos:] if pacer is None else view[pos:pos + _READ_STEP])
            if not got:
                raise _damaged(f"{shown_text(relative)} is shorter than the manifest says.", relative)
            pos += got
            if pacer is not None:
                pacer.step(got)
        with aside():
            more = f.read(1)
        if more:
            raise _damaged(f"{shown_text(relative)} is longer than the manifest says.", relative)
    view.release()
    return buffer


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


def _read_manifest(folder: _Folder) -> tuple:
    """``(document, size in bytes)``, the manifest checked for its kind,
    schema and fields."""
    fd, info = folder.open(MANIFEST)
    try:
        if info.st_size > MAX_MANIFEST_BYTES:
            raise _too_large(f"manifest.json is larger than {MAX_MANIFEST_BYTES:,} bytes.", info.st_size)
        data = bytearray()
        with aside():
            crossing("the opening of a file")
            with os.fdopen(fd, "rb", buffering=0, closefd=False) as f:
                while len(data) <= MAX_MANIFEST_BYTES:
                    chunk = f.read(min(_CHUNK, MAX_MANIFEST_BYTES + 1 - len(data)))
                    if not chunk:
                        break
                    data += chunk
    finally:
        _close_fd(fd)
    if len(data) > MAX_MANIFEST_BYTES:
        raise _too_large(f"manifest.json is larger than {MAX_MANIFEST_BYTES:,} bytes.")
    document = load_document(data, limit_bytes=MAX_MANIFEST_BYTES, what="archive manifest")
    schema = document.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < 1:
        raise _malformed("The manifest's schema is a positive whole number.", ("schema",), schema)
    if schema > ARCHIVE_SCHEMA:
        raise QueryFileError(
            _issue(
                "file.newer_schema",
                f"The archive was written by a newer version of cendat (schema {schema}; this version reads up to {ARCHIVE_SCHEMA}).",
                schema,
                ("schema",),
            )
        )
    while schema < ARCHIVE_SCHEMA:
        migrate = ARCHIVE_MIGRATIONS.get(schema)
        if migrate is None and schema in DEVELOPMENT_SCHEMAS:
            raise _malformed(f"This folder was saved by a development version of cendat (archive schema {schema}, never "
                             "released), and this version cannot read it: run its query again to save it anew.",
                             ("schema",), schema)
        if migrate is None:
            raise _malformed(f"The archive's schema {schema} is older than this version can read.", ("schema",), schema)
        document = migrate(document)
        schema += 1
    if document.get("kind") != ARCHIVE_KIND:
        raise _malformed("This folder does not hold a cendat result archive.", ("kind",), document.get("kind"))
    return _fields(document, (), _TOP, _TOP_OPTIONAL), len(data)


def _query(document: dict) -> Any:
    return read_query_part(document["query"], ("query",))


def _inventory(document: dict) -> dict:
    """The inventory, checked for shape and limits: ``{path: (bytes,
    sha256)}`` in listed order."""
    inventory = _list(document["files"], ("files",))
    if len(inventory) > MAX_FILES + 1 + MAX_APP_FILES:
        raise _too_large(f"An archive has at most {MAX_FILES:,} data files, its ledger and {MAX_APP_FILES} of a front end's files.",
                         len(inventory))
    known: dict = {}
    data_bytes = geometry_bytes = app_bytes = 0
    n_files = 0
    folded: set = set()
    for k, entry in enumerate(inventory):
        entry = _fields(entry, ("files", k), ("path", "bytes", "sha256"))
        name = entry["path"]
        if not isinstance(name, str) or _FILE_RE.fullmatch(name) is None:
            raise _malformed("An archive file is named ledger.jsonl, sets/NNNN.bin, geometry/NNNN.jsonl or app/NAME.",
                             ("files", k, "path"), name)
        if name.startswith(APP + "/") and app_name_problem(name[len(APP) + 1:]) is not None:
            raise _malformed("A front end's file in an archive has a plain name.", ("files", k, "path"), name)
        size = _count(entry["bytes"], "files.bytes")
        digest = entry["sha256"]
        if not isinstance(digest, str) or _SHA_RE.fullmatch(digest) is None:
            raise _malformed("A file's sha256 is 64 hexadecimal digits.", ("files", k, "sha256"), digest)
        if name in known:
            raise _malformed("A data file is listed twice.", ("files", k, "path"), name)
        if name == LEDGER:
            if size > MAX_LEDGER_BYTES:
                raise _too_large(f"An archive's ledger holds at most {MAX_LEDGER_BYTES:,} bytes.", size)
        elif name.startswith(APP + "/"):
            if name.lower() in folded:
                raise _malformed("Two of a front end's files differ only in case.", ("files", k, "path"), name)
            folded.add(name.lower())
            app_bytes += size
            if len(folded) > MAX_APP_FILES or app_bytes > MAX_APP_BYTES:
                raise _too_large(f"An archive holds at most {MAX_APP_FILES} of a front end's files, "
                                 f"{MAX_APP_BYTES:,} bytes in all.", name)
        else:
            n_files += 1
            if name.startswith("sets/"):
                data_bytes += size
            else:
                geometry_bytes += size
        known[name] = (size, digest)
    if n_files > MAX_FILES:
        raise _too_large(f"An archive has at most {MAX_FILES:,} data files.", n_files)
    if data_bytes > MAX_DATA_BYTES:
        raise _too_large(f"An archive's data files hold at most {MAX_DATA_BYTES:,} bytes.", data_bytes)
    if geometry_bytes > MAX_GEOMETRY_BYTES:
        raise _too_large(f"An archive's boundaries hold at most {MAX_GEOMETRY_BYTES:,} bytes.", geometry_bytes)
    if LEDGER not in known:
        raise _damaged("The archive's inventory does not list its ledger.", LEDGER)
    return known


class _Plan:
    """What the manifest says about one set, checked for shape: what to
    read and what it must hold."""

    __slots__ = ("columns", "state", "n_rows", "file", "n_segments", "n_ranges", "n_fragments", "fragment_rows", "geometry",
                 "features")


def _occurrence_problem(columns: tuple) -> Optional[str]:
    """Why the columns' occurrences are not the ones their order gives (the
    first of a name is 1, the next 2, ...), or None: an occurrence is
    derived, never read."""
    seen: dict = {}
    for c in columns:
        seen[c.name] = seen.get(c.name, 0) + 1
        if c.occurrence != seen[c.name]:
            return f"column {c.index} is occurrence {c.occurrence} of its name, but its place makes it {seen[c.name]}"
    return None


def _plan_sets(document: dict, n_targets: int, known: dict) -> list:
    sets_doc = _list(document["sets"], ("sets",))
    if len(sets_doc) != n_targets:
        raise _damaged("The archive has one set per target of its query.", len(sets_doc))
    plans = []
    referenced: set = {LEDGER}
    rows = features = 0
    for i, entry in enumerate(sets_doc):
        entry = _fields(entry, ("sets", i), _SET_FIELDS)
        if entry["target"] != i or isinstance(entry["target"], bool):
            raise _malformed("Sets are listed in target order.", ("sets", i, "target"), entry["target"])
        p = _Plan()
        cols = entry["columns"]
        p.columns = None if cols is None else tuple(read_part(read_column, c, ("sets", i, "columns", j)) for j, c in enumerate(_list(cols, ("sets", i, "columns"))))
        if p.columns is not None and [c.index for c in p.columns] != list(range(len(p.columns))):
            raise _damaged("A set's columns are numbered in order.")
        if p.columns is not None and len({(c.name, c.occurrence) for c in p.columns}) != len(p.columns):
            raise _damaged("A set names a column and occurrence twice.")
        if p.columns is not None and _occurrence_problem(p.columns):
            raise _damaged(f"Set {i}: {clipped(_occurrence_problem(p.columns))}.")
        p.state = entry["state"]
        if p.state not in ("data", "empty", "partial", "unresolved"):
            raise _malformed("A set's state is data, empty, partial or unresolved.", ("sets", i, "state"), p.state)
        p.n_rows = _count(entry["n_rows"], f"sets[{i}].n_rows")
        p.n_segments = _count(entry["segments"], f"sets[{i}].segments")
        p.n_ranges = _count(entry["ranges"], f"sets[{i}].ranges")
        p.n_fragments = _count(entry["fragments"], f"sets[{i}].fragments")
        p.fragment_rows = _count(entry["fragment_rows"], f"sets[{i}].fragment_rows")
        p.file = entry["file"]
        if p.n_segments or p.n_fragments:
            if not isinstance(p.file, str) or p.file not in known or not p.file.startswith("sets/"):
                raise _damaged("A set's data file is not in the inventory.", p.file)
        elif p.file is not None:
            raise _damaged("A set with no rows or fragments names a data file.", p.file)
        if not p.n_segments and (p.n_rows or p.n_ranges):
            raise _damaged("A set's row count does not match its segments.", p.n_rows)
        if not p.n_fragments and p.fragment_rows:
            raise _damaged("A set's fragment rows do not match its fragments.", p.fragment_rows)
        if p.columns is None and (p.n_rows or p.n_segments):
            raise _damaged("A set whose columns were never learned has rows.")
        rows += p.n_rows + p.fragment_rows
        geo = entry["geometry"]
        p.geometry = None
        p.features = 0
        if geo is not None:
            geo = _fields(geo, ("sets", i, "geometry"), ("file", "features"))
            gfile = geo["file"]
            if not isinstance(gfile, str) or gfile not in known or not gfile.startswith("geometry/"):
                raise _damaged("A set's geometry file is not in the inventory.", gfile)
            p.geometry = gfile
            p.features = _count(geo["features"], "geometry.features")
            features += p.features
        for name in (p.file, p.geometry):
            if name is not None:
                if name in referenced:
                    raise _damaged("Two sets share a file.", name)
                referenced.add(name)
        plans.append(p)
    if rows > MAX_ROWS:
        raise _too_large(f"An archive holds at most {MAX_ROWS:,} rows.", rows)
    if features > MAX_FEATURES:
        raise _too_large(f"An archive holds at most {MAX_FEATURES:,} features.", features)
    unused = [n for n in known if n not in referenced and not n.startswith(APP + "/")]
    if unused:
        raise _damaged("The inventory lists a file no set uses.", unused[0])
    if _count(document["n_rows"], "n_rows") != sum(p.n_rows for p in plans):
        raise _damaged("The archive's row count does not match its sets.", document["n_rows"])
    if _count(document["n_features"], "n_features") != features:
        raise _damaged("The archive's feature count does not match its sets.", document["n_features"])
    return plans


class ArchiveFiles:
    """The verified contents of one loaded archive's data files, shared by
    every result that reads from them and released when the last one
    closes. Each is held in memory, or, for a result loaded with
    ``map_files=True``, as a read-only map of the file."""

    def __init__(self) -> None:
        self._buffers: dict = {}
        self._views: list = []
        self._parts: list = []
        self._count = 0
        self._lock = threading.Lock()
        self.closed = False

    def add(self, name: str, folder: _Folder, size: int, digest: str, mapped: bool) -> Any:
        """Open ``name`` once, check its length and checksum through that
        handle, and keep the bytes that were checked. Returns the buffer
        (a ``bytearray`` or an ``mmap``) and a read-only view of it."""
        fd, info = folder.open(name)
        try:
            if info.st_size != size:
                raise _damaged("A data file's length does not match the manifest.", name)
            if mapped and size:
                with aside():
                    buffer: Any = mmap.mmap(fd, size, access=mmap.ACCESS_READ)
            else:
                buffer = _read_fd(fd, size, name)
        finally:
            _close_fd(fd)
        self._buffers[name] = buffer
        view = memoryview(buffer)
        self._views.append(view)
        if not mapped:
            view = view.toreadonly()
            self._views.append(view)
        h = hashlib.sha256()
        pacer = current_pacer()
        for k in range(0, size, _CHUNK):
            with aside() if mapped else contextlib.nullcontext():  # a mapped file is read here
                h.update(view[k:k + _CHUNK])
            if pacer is not None:
                # A mapped file is read as it is hashed: its bytes count here.
                pacer.step(min(_CHUNK, size - k) if mapped else 0)
        if h.hexdigest() != digest:
            raise _damaged("A data file's checksum does not match the manifest.", name)
        return buffer, view

    def view(self, base: memoryview, offset: int, nbytes: int, typecode: Optional[str]) -> Any:
        """A part of a file, for the thread that loads it."""
        part = base[offset:offset + nbytes]
        self._views.append(part)
        if typecode is None:
            return part
        if sys.byteorder != "little":  # pragma: no cover - little-endian targets
            copy = array(typecode, part.tobytes())
            copy.byteswap()
            return copy
        cast = part.cast(typecode)
        self._views.append(cast)
        return cast

    def shared(self, view: Any, offset: int) -> Any:
        """The part of a file that ``view`` (:meth:`view`) shows, for a column
        that any number of threads will read: ``view`` itself where one will do
        (:data:`cendat.engine.store.ONE_VIEW`), else what makes one for each
        reader until the files close."""
        if store.ONE_VIEW:
            return view
        if not isinstance(view, memoryview):  # pragma: no cover - a copy, on a big-endian machine
            return Shared(view)
        part = _Part(view, offset)
        self._parts.append(part)
        return part

    def acquire(self) -> None:
        with self._lock:
            if self.closed:
                raise RunStateError(Issue(code="run.bad_state", message="The files of this archive have been closed."))
            self._count += 1

    def release(self) -> None:
        with self._lock:
            self._count -= 1
            last = self._count <= 0
        if last:
            self.close()

    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
        for part in self._parts:
            part.close()
        self._parts.clear()
        for v in reversed(self._views):
            v.release()
        self._views.clear()
        for b in self._buffers.values():
            if isinstance(b, mmap.mmap):
                try:
                    b.close()
                except BufferError:
                    # A reader's own view is still alive (in the frames of an
                    # exception somebody keeps): the map goes with it.
                    pass
        self._buffers.clear()


class _Part(Shared):
    """A part of one of an archive's files (:meth:`ArchiveFiles.shared`). Once
    the files are closed it holds nothing, and no view of it can be had."""

    __slots__ = ("_where", "_format")

    def __init__(self, view: memoryview, offset: int) -> None:
        super().__init__(view.obj)
        self._where = slice(offset, offset + view.nbytes)
        self._format = view.format

    def view(self) -> memoryview:
        return memoryview(self._held)[self._where].toreadonly().cast(self._format)

    def close(self) -> None:
        self._held = None


#: The name earlier versions gave the holder of a loaded archive's files.
MappedFiles = ArchiveFiles


class _Layout:
    """Where the next buffer of a data file must start. The writer lays the
    buffers out one after another in a fixed order (each segment's columns
    in order, then the index, then each fragment's columns), each aligned to
    8 bytes, and the layout follows the last one: so a buffer that overlaps
    another, leaves a gap or is declared with another width or count than
    was written is found."""

    __slots__ = ("pos",)

    def __init__(self) -> None:
        self.pos = len(SIGNATURE)

    def take(self, offset: int, nbytes: int, where: str) -> None:
        expected = self.pos + (-self.pos) % 8
        if offset != expected:
            raise _damaged(f"{where} is not where the buffer before it ends.", offset)
        self.pos = offset + nbytes

    def end(self, offset: int, name: str) -> None:
        """The buffers end where the layout begins (at the next multiple
        of 8 bytes)."""
        if self.pos + (-self.pos) % 8 != offset:
            raise _damaged("A data file holds bytes no buffer accounts for.", name)


def _section(files: ArchiveFiles, base: memoryview, desc: Any, typecodes: Optional[tuple], n: Optional[int], where: str,
             layout: _Layout) -> Any:
    """One buffer of a column: typed (``typecodes`` lists the types it may
    have, and it holds exactly ``n`` entries) or raw bytes."""
    if typecodes is not None:
        desc = _fields(desc, (where,), ("offset", "type", "count"))
        typecode = desc["type"]
        if typecode not in typecodes:
            raise _malformed(f"{where} has a buffer type other than {', '.join(typecodes)}.", (where,), typecode)
        count = _count(desc["count"], where + ".count")
        if count != n:
            raise _damaged(f"{where} has {count:d} entries, not {n:d}.", count)
        nbytes = count * _ITEMSIZE[typecode]
    else:
        desc = _fields(desc, (where,), ("offset", "length"))
        typecode = None
        nbytes = _count(desc["length"], where + ".length")
    offset = _count(desc["offset"], where + ".offset")
    if offset % 8:
        raise _damaged(f"{where} is not aligned.", offset)
    if offset < len(SIGNATURE) or offset + nbytes > base.nbytes:
        raise _damaged(f"{where} lies outside its data file.", offset)
    layout.take(offset, nbytes, where)
    return files.view(base, offset, nbytes, typecode)


def _text_problem(ends: Any, blob: memoryview, null_bit: int) -> Optional[str]:
    """Why a text column's offsets and text are inconsistent, or None: each
    offset at or after the one before, within the text and at a character
    boundary; a null cell takes no bytes; the last offset is the text's end;
    the text is valid UTF-8."""
    mask = null_bit - 1
    size = blob.nbytes
    prev = 0
    pacer = current_pacer()
    for k, e in enumerate(ends):
        if not k % 8192:
            if pacer is not None and not k % 65_536:
                pacer.step()
            else:
                step()
        if e & null_bit:
            if e & mask != prev:
                return "a null cell takes bytes"
        else:
            if e < prev or e > size:
                return "the offsets go backwards or run past the text"
            if e < size and 0x80 <= blob[e] < 0xC0:
                return "an offset falls inside a character"
            prev = e
    if prev != size:
        return "text follows the last cell"
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        for k in range(0, size, _CHUNK):
            decoder.decode(blob[k:k + _CHUNK])
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return "the text is not valid UTF-8"
    return None


def _load_column(files: ArchiveFiles, base: memoryview, desc: Any, n: int, where: str, layout: _Layout) -> Any:
    if not isinstance(desc, dict):
        raise _malformed(f"{where} is an object.", (where,))
    kind = desc.get("kind")
    if kind == "dict":
        desc = _fields(desc, (where,), ("kind", "values", "codes"))
        values = desc["values"]
        if (
            not isinstance(values, list)
            or not values
            or len(values) > MAX_DICT_VALUES
            or not all(v is None or isinstance(v, str) for v in values)
        ):
            raise _malformed(f"{where}: a dictionary column's values are 1 to {MAX_DICT_VALUES:,} texts or nulls.", (where,))
        if len(set(values)) != len(values):
            raise _damaged(f"{where}: a dictionary column lists a value twice.")
        codes = _section(files, base, desc["codes"], ("B", "H"), n, where + ".codes", layout)
        if n and max(codes) >= len(values):
            raise _damaged(f"{where}: a code points past the column's values.")
        return DictColumn(tuple(values), files.shared(codes, desc["codes"]["offset"]))
    if kind == "int":
        desc = _fields(desc, (where,), ("kind", "data"))
        data = _section(files, base, desc["data"], ("i", "q"), n, where + ".data", layout)
        return IntColumn(files.shared(data, desc["data"]["offset"]), INT32_NULL if data.itemsize == 4 else INT64_NULL)
    if kind == "text":
        desc = _fields(desc, (where,), ("kind", "wide", "ends", "blob"))
        wide = desc["wide"]
        if not isinstance(wide, bool):
            raise _malformed(f"{where}.wide is true or false.", (where, "wide"), wide)
        ends = _section(files, base, desc["ends"], ("Q",) if wide else ("I",), n, where + ".ends", layout)
        blob = _section(files, base, desc["blob"], None, None, where + ".blob", layout)
        null_bit = (1 << 63) if wide else (1 << 31)
        problem = _text_problem(ends, blob, null_bit)
        if problem:
            raise _damaged(f"{where}: {problem}.")
        return TextColumn(files.shared(ends, desc["ends"]["offset"]), files.shared(blob, desc["blob"]["offset"]), null_bit)
    raise _malformed(f"{where} names an unknown column layout.", (where,), kind)


def _load_segment(files: ArchiveFiles, base: memoryview, desc: Any, width: int, where: str, layout: _Layout, *,
                  rows: bool = True) -> Segment:
    """One segment: of a set's rows (``rows``: it holds at least one), or
    of a fragment."""
    desc = _fields(desc, (where,), ("n_rows", "columns"))
    n = _count(desc["n_rows"], where + ".n_rows")
    cols = desc["columns"]
    if not isinstance(cols, list) or len(cols) != width:
        raise _damaged(f"{where} has {len(cols) if isinstance(cols, list) else 'no'} columns, not {width:d}.")
    if width == 0 and n:
        raise _damaged(f"{where} declares {n:d} rows and no column to hold them.", n)
    if rows and not n:
        raise _damaged(f"{where} holds no rows.")
    columns = tuple(_load_column(files, base, c, n, f"{where}.columns[{j}]", layout) for j, c in enumerate(cols))
    pacer = current_pacer()
    if pacer is not None:
        pacer.step(sum(c.nbytes for c in columns))
    return Segment(columns, n, holder=files)


def _trailer(base: memoryview, name: str) -> tuple:
    """``(offset, length)`` of a data file's layout, from its trailer,
    checked against the file: the layout lies after the signature and the
    file ends with it, its padding and the trailer."""
    size = base.nbytes
    end = size - TRAILER.size
    if end < len(SIGNATURE):
        raise _damaged("A data file is too short to hold its layout.", name)
    offset, length = TRAILER.unpack(bytes(base[end:]))
    if offset % 8 or offset < len(SIGNATURE) or offset > end or length > end - offset or (offset + length + 7) // 8 * 8 != end:
        raise _damaged("A data file's layout is not where its trailer says.", name)
    if length > MAX_LAYOUT_BYTES:
        raise _too_large(f"A data file's layout is larger than {MAX_LAYOUT_BYTES:,} bytes.", name)
    return offset, length


def _id_table(value: Any, pattern: Any, where: tuple, what: str) -> list:
    ids = _list(value, where)
    for k, x in enumerate(ids):
        if not isinstance(x, str) or pattern.fullmatch(x) is None:
            raise _malformed(f"The index names {what} by id.", where + (k,), x)
    if len(set(ids)) != len(ids):
        raise _damaged(f"The index lists {what} twice.")
    return ids


def _load_index(files: ArchiveFiles, base: memoryview, layout_doc: dict, segments: list, p: Any, where: str, layout: _Layout,
                leaves: dict, works: dict) -> list:
    """The set's pieces, from its index: each range names a leaf of the
    ledger, a reply and a segment, lies inside the segment, and the ranges
    of each segment cover every one of its rows exactly once."""
    partitions = _id_table(layout_doc["partitions"], PARTITION_ID_RE, (where, "partitions"), "a partition")
    replies = _id_table(layout_doc["works"], WORK_ID_RE, (where, "works"), "a reply")
    flat = _section(files, base, layout_doc["ranges"], ("I",), 5 * p.n_ranges, where + ": ranges", layout).tolist()
    used_partitions, used_works = set(), set()
    spans: list = [[] for _ in segments]
    pieces = []
    total = 0
    for k in range(0, len(flat), 5):
        pi, wi, si, first, n = flat[k:k + 5]
        if pi >= len(partitions) or wi >= len(replies) or si >= len(segments):
            raise _damaged("A range of the index names a partition, reply or segment the data file does not have.", k // 5)
        segment = segments[si]
        if n == 0 or first + n > segment.n_rows:
            raise _damaged("A range of the index lies outside its segment.", k // 5)
        pid = leaves.get(partitions[pi])
        if pid is None:
            raise _damaged("A segment belongs to a partition that is not a leaf of the ledger.", partitions[pi])
        used_partitions.add(pi)
        used_works.add(wi)
        spans[si].append((first, n))
        pieces.append(Piece(segment, first, n, pid, works.get(replies[wi], replies[wi])))
        total += n
    for segment, held in zip(segments, spans):
        held.sort()
        pos = 0
        for first, n in held:
            if first != pos:
                pos = -1
                break
            pos += n
        if pos != segment.n_rows:
            raise _damaged("The ranges of a segment overlap or leave rows out: every row belongs to exactly one leaf.", where)
    if len(used_partitions) != len(partitions) or len(used_works) != len(replies):
        raise _damaged("The index lists a partition or reply that no range uses.", where)
    if total != p.n_rows:
        raise _damaged("A set's row count does not match its index.", p.n_rows)
    return pieces


def _load_data(files: ArchiveFiles, folder: "_Folder", i: int, p: Any, known: dict, mapped: bool, leaves: dict,
               works: dict) -> tuple:
    """``(pieces, fragments)`` of one set's data file, every part of it
    checked."""
    _buffer, base = files.add(p.file, folder, *known[p.file], mapped)
    if bytes(base[: len(SIGNATURE)]) != SIGNATURE:
        raise _damaged("A data file does not begin with the archive signature.", p.file)
    offset, length = _trailer(base, p.file)
    document = load_document(bytes(base[offset:offset + length]), limit_bytes=MAX_LAYOUT_BYTES, what="data file layout")
    where = p.file
    document = _fields(document, (where,), _LAYOUT_FIELDS)
    seg_docs = _list(document["segments"], (where, "segments"))
    frag_docs = _list(document["fragments"], (where, "fragments"))
    if len(seg_docs) != p.n_segments or len(frag_docs) != p.n_fragments:
        raise _damaged("A data file holds another number of segments or fragments than the manifest says.", where)
    width = len(p.columns or ())
    layout = _Layout()
    segments = [_load_segment(files, base, sd, width, f"{where}: segments[{k}]", layout) for k, sd in enumerate(seg_docs)]
    pieces = _load_index(files, base, document, segments, p, where, layout, leaves, works)
    fragments = []
    fragment_rows = 0
    for k, fd in enumerate(frag_docs):
        fd = _fields(fd, (where, "fragments", k), ("id", "work", "partition", "columns", "segment"))
        fcols = tuple(
            read_part(read_column, c, ("sets", i, "fragments", k, "columns", j))
            for j, c in enumerate(_list(fd["columns"], ("sets", i, "fragments", k, "columns")))
        )
        if [c.index for c in fcols] != list(range(len(fcols))):
            raise _damaged("A fragment's columns are numbered in order.")
        if _occurrence_problem(fcols):
            raise _damaged(f"A fragment of set {i}: {clipped(_occurrence_problem(fcols))}.")
        fid, work, partition = fd["id"], fd["work"], fd["partition"]
        if (
            not isinstance(fid, str) or FRAGMENT_ID_RE.fullmatch(fid) is None
            or not isinstance(work, str) or WORK_ID_RE.fullmatch(work) is None
            or not isinstance(partition, str) or PARTITION_ID_RE.fullmatch(partition) is None
        ):  # fmt: skip
            raise _malformed("A fragment names its id, its work and its partition.", ("sets", i, "fragments", k), fid)
        seg = _load_segment(files, base, fd["segment"], len(fcols), f"{where}: fragments[{k}]", layout, rows=False)
        fragment_rows += seg.n_rows
        fragments.append(StoredFragment(work, partition, fcols, seg, id=fid))
    if fragment_rows != p.fragment_rows:
        raise _damaged("A set's fragments hold another number of rows than the manifest says.", p.fragment_rows)
    layout.end(offset, p.file)
    return pieces, fragments


def _load_features(buffer: Any, size: int, declared: int, name: str) -> dict:
    """The features of one verified geometry file. Each line is found
    within :data:`MAX_GEOMETRY_LINE` bytes of its start, so no oversized line
    is ever copied out; identifiers are unique; every feature is a usable
    geometry; there are as many as the manifest declares."""
    features: dict = {}
    pos = 0
    k = 0
    pacer = current_pacer()
    while pos < size:
        end = buffer.find(b"\n", pos, min(size, pos + MAX_GEOMETRY_LINE + 1))
        if end < 0:
            if size - pos > MAX_GEOMETRY_LINE:
                raise _too_large("A feature is larger than the archive allows.", name)
            raise _damaged(f"The last feature of {name} has no line end.", name)
        line = bytes(buffer[pos:end])
        pos = end + 1
        k += 1
        if pacer is not None and not k % 256:
            pacer.step()
        else:
            step()
        if k > declared:
            raise _damaged(f"{name} holds more features than the manifest says.", name)
        try:
            obj = _fields(load_document(line, limit_bytes=MAX_GEOMETRY_LINE, what="feature"), (name, k), ("geoid", "bounds", "geojson"))
            bounds = obj["bounds"]
            if not isinstance(bounds, list):
                raise ValueError("bounds are a list")
            feature = Feature(geoid=obj["geoid"], geojson=obj["geojson"], bounds=tuple(bounds))
        except (QueryError, ValueError, TypeError):
            raise _damaged(f"Feature {k:d} of {name} is not a usable boundary.", name) from None
        # The bounds are computed from the rings; the stored ones must agree.
        if tuple(float(b) for b in bounds) != feature.bounds:
            raise _damaged(f"Feature {k:d} of {name} has bounds other than its rings give.", feature.geoid)
        if feature.geoid in features:
            raise _damaged(f"Feature {k:d} of {name} repeats an identifier.", feature.geoid)
        features[feature.geoid] = feature
    if k != declared:
        raise _damaged(f"{name} holds fewer features than the manifest says.", name)
    return features


def load_result(folder: Any, *, map_files: bool = False, cancel: Any = None, progress: Any = None) -> StoredResult:
    """Read a saved result back, treating the folder as untrusted (see the
    module docstring).

    **Cancel and progress.** ``cancel`` (anything with ``cancelled``) is
    checked between steps of the work: every 8 MiB read, every 1 MiB
    hashed, every segment decoded and every :data:`~.store.PACE_ROWS` rows
    checked; a cancel raises ``OperationCancelled``, and nothing is
    returned or held (every buffer and map is let go).
    ``progress(done, total)`` is called on the calling thread at most about
    20 times a second, and once at the end with ``done == total``; the unit
    is bytes: the archive's files (as its manifest lists them) once as they
    are read and checked, and its data files twice more, once as they are
    decoded and once as their rows are checked against the ledger (an
    estimate of the work; ``done`` never goes back or passes ``total``).
    It is first called once the manifest has been read. An exception from
    ``progress`` ends the load as a cancel does and is raised as it was.

    **What is held, and what a map cannot promise.** By default every data
    file is read into memory through the handle it was checked on, and the
    result reads only those private bytes: later changes to the files, or
    deleting them, cannot affect it. With ``map_files=True`` the data files
    are instead mapped read-only after the same checks (made on the mapped
    bytes), which costs no memory up front and suits archives larger than
    memory, but a map is backed by a file other programs can still change:
    a change after loading is not detected, and on Linux and macOS
    truncating a mapped file makes the next read of the lost part end the
    process (Windows refuses to truncate a mapped file). Choose it only for
    archives in a folder nothing else writes to. Without an extra package
    there is no way to lock a file against other writers on every system,
    so the safe choice is the default.

    The result holds its buffers (or maps) until ``close()``.
    """
    path = _check_folder(folder)
    check_pacing(cancel, progress)
    pacer = Pacer(cancel, progress, 0, "load")
    with unwrapped():
        try:
            with pacer.installed(), _Folder(path) as handle:
                result = _load(handle, bool(map_files))
        except QueryFileError as exc:
            raise _as_archive_error(exc) from None
        except QueryError as exc:  # pragma: no cover - a guard: contract values read here raise QueryFileError
            raise QueryFileError(tuple(_issue("file.malformed", i.message, i.value, i.path) for i in exc.issues)) from exc
        except OSError as exc:
            raise _damaged("The archive could not be read.", type(exc).__name__) from exc
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, UnicodeError, RecursionError) as exc:
            # every check above is explicit; this is the last guard of the contract
            raise _damaged("The archive holds something this version cannot read.", type(exc).__name__) from exc
        try:
            pacer.finish()
        except BaseException:
            result.close()
            raise
        return result


#: The codes an archive's error carries; a nested document's own codes (a
#: bad product in the query, say) are reported as ``file.malformed``.
ARCHIVE_CODES = frozenset(
    {"file.not_found", "file.damaged", "file.malformed", "file.newer_schema", "query.too_large", "file.unknown_field", "file.missing_field"}
)


def _as_archive_error(exc: QueryFileError) -> QueryFileError:
    if all(i.code in ARCHIVE_CODES for i in exc.issues):
        return exc
    return QueryFileError(
        tuple(i if i.code in ARCHIVE_CODES else Issue(code="file.malformed", message=i.message, field="file", path=i.path, value=i.value)
              for i in exc.issues)
    )


def _ids(document: dict) -> tuple:
    run_id = document["run_id"]
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise _malformed("run_id is a run identifier.", ("run_id",), run_id)
    parent = document["parent_run_id"]
    if parent is not None and (not isinstance(parent, str) or RUN_ID_RE.fullmatch(parent) is None):
        raise _malformed("parent_run_id is a run identifier or null.", ("parent_run_id",), parent)
    digest = document["plan_digest"]
    if digest is not None and (not isinstance(digest, str) or _DIGEST_RE.fullmatch(digest) is None):
        raise _malformed("plan_digest is 'sha256:' and 64 hexadecimal digits, or null.", ("plan_digest",), digest)
    return run_id, parent, digest


class _Manifest:
    """A manifest read in full: every part of it parsed and checked for
    shape, before any other file is read. The coverage, failures and
    notices are read from the ledger afterwards (:func:`_read_ledger`)."""

    __slots__ = ("query", "coverage", "resolution", "run_id", "parent_run_id", "plan_digest", "started_at", "finished_at",
                 "catalog_generation", "policy_version", "capability_version", "policy", "failures", "notices", "known",
                 "plans", "ledger", "complete")


def _parse_manifest(document: dict) -> _Manifest:
    """Every part of a manifest read (see :class:`_Manifest`); the one
    reading the loader and the test of an archive folder share."""
    m = _Manifest()
    m.query = _query(document)
    m.resolution = read_part(read_resolution, document["resolution"], ("resolution",))
    ledger = _fields(document["ledger"], ("ledger",), _LEDGER_COUNTS)
    m.ledger = {k: _count(ledger[k], f"ledger.{k}") for k in _LEDGER_COUNTS}
    _parse_time(document["created_at"], "created_at")
    m.run_id, m.parent_run_id, m.plan_digest = _ids(document)
    if m.plan_digest is None and m.resolution.finished:
        raise _damaged("A resolved result has no plan digest.")
    m.started_at = _parse_time(document["started_at"], "started_at")
    m.finished_at = _parse_time(document["finished_at"], "finished_at")
    m.catalog_generation = _count(document["catalog_generation"], "catalog_generation")
    m.policy_version = _count(document["policy_version"], "policy_version")
    m.capability_version = _count(document["capability_version"], "capability_version")
    m.policy = PlanPolicy(version=m.policy_version) if "policy" not in document else read_part(read_policy, document["policy"], ("policy",))
    if m.policy.version != m.policy_version:
        raise _damaged("The archive's planner policy does not have its policy version.")
    if not isinstance(document["complete"], bool):
        raise _malformed("complete is true or false.", ("complete",), document["complete"])
    m.complete = document["complete"]
    m.known = _inventory(document)
    m.plans = _plan_sets(document, len(m.query.targets), m.known)
    return m


def _with_lists(record: Any, lists: list, where: tuple) -> Any:
    """A work record with the numbers of its column lists replaced by the
    lists (shared, not copied)."""
    work = record.get("work") if isinstance(record, dict) else None
    for outer, key in _LISTS:
        part = work.get(outer) if isinstance(work, dict) else None
        if isinstance(part, dict):
            ref = part.get(key)
            if isinstance(ref, int) and not isinstance(ref, bool):
                if not 0 <= ref < len(lists):
                    raise _malformed("A work record names a list of columns not written before it.", where + ("work", outer, key), ref)
                part[key] = lists[ref]
    return record


def _shared(record: WorkRecord, tuples: dict) -> WorkRecord:
    """The work record with its column lists (a request's ``get``, an
    expectation's ``columns``) as tuples shared by every record that names
    them, as the records of a run share them, so a loaded result does not
    hold a copy of each list per request. A record whose lists are already
    the shared ones is returned as it is; any other is rebuilt with
    :func:`dataclasses.replace`, which validates the new objects as their
    constructors always do (and keeps the tuple given: each normalises with
    ``tuple()``)."""
    work = record.work
    changes = {}
    for name, key in (("request", "get"), ("expects", "columns")):
        part = getattr(work, name)
        names = getattr(part, key, None)
        if isinstance(names, tuple):
            shared = tuples.setdefault(names, names)
            if shared is not names:
                changes[name] = dataclasses.replace(part, **{key: shared})
    if not changes:
        return record
    return dataclasses.replace(record, work=dataclasses.replace(work, **changes))


def _read_intent(r: Any, value: Any, path: tuple) -> Any:
    """An intent, read as the coverage reads one."""
    o = r.obj(value, path, ("id", "target", "clauses", "geometry"))
    if not isinstance(o, dict):
        return o
    return r.build(
        path,
        Intent,
        id=r.text(o["id"], path + ("id",)),
        target=r.integer(o["target"], path + ("target",)),
        clauses=r.array(o["clauses"], path + ("clauses",), r.integer),
        geometry=r.boolean(o["geometry"], path + ("geometry",)),
    )


#: How each kind of ledger record is read, and where its problems are
#: reported.
_LEDGER_READERS = {
    "intent": (_read_intent, ("coverage", "intents")),
    "partition": (read_partition_coverage, ("coverage", "partitions")),
    "work": (read_work_record, ("coverage", "work")),
    "discovery": (read_discovery, ("coverage", "discoveries")),
    "witness": (read_witness, ("coverage", "witnesses")),
    "failure": (read_failure, ("failures",)),
    "notice": (read_issue, ("notices",)),
}


#: Ledger records read between two steps of a load's pacer.
LEDGER_STEP = 1024


def _ledger_parts(data: Any, size: int) -> tuple:
    """The records of a verified ledger file, read one at a time (each line
    found within :data:`MAX_LEDGER_LINE` bytes of its start), by kind, and
    the number of column lists. A load's pacer (:func:`current_pacer`) is
    stepped every :data:`LEDGER_STEP` records, so a cancel stops the
    reading of a long ledger."""
    pacer = current_pacer()
    lists: list = []
    tuples: dict = {}
    parts: dict = {kind: [] for kind in _LEDGER_KINDS}
    rank = 0
    pos = 0
    k = 0
    while pos < size:
        if pacer is not None and k % LEDGER_STEP == 0:
            pacer.step()
        elif not k % 16:
            step()
        end = data.find(b"\n", pos, min(size, pos + MAX_LEDGER_LINE + 1))
        if end < 0:
            if size - pos > MAX_LEDGER_LINE:
                raise _too_large("A ledger record is larger than the archive allows.", LEDGER)
            raise _damaged("The last record of the ledger has no line end.", LEDGER)
        k += 1
        where = (LEDGER, k)
        record = load_document(bytes(data[pos:end]), limit_bytes=MAX_LEDGER_LINE, what="ledger record")
        pos = end + 1
        if len(record) != 1:
            raise _malformed(f"Record {k} of the ledger is an object with one field, its kind.", where)
        ((kind, value),) = record.items()
        if kind == "columns":
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise _malformed(f"Record {k} of the ledger is a list of column names.", where)
            lists.append(value)
            continue
        if kind not in parts:
            raise _malformed(f"Record {k} of the ledger is of an unknown kind.", where, kind)
        order = _LEDGER_KINDS.index(kind)
        if order < rank:
            raise _malformed(f"Record {k} of the ledger is out of order: intents, partitions, work, discoveries, witnesses, failures, then "
                             "notices.", where, kind)
        rank = order
        read, path = _LEDGER_READERS[kind]
        if kind == "work":
            value = _with_lists(value, lists, where)
        item = read_part(read, value, path + (len(parts[kind]),))
        parts[kind].append(_shared(item, tuples) if kind == "work" else item)
    return parts, len(lists)


def _read_ledger(folder: "_Folder", m: _Manifest) -> None:
    """Read the ledger file, checked through the handle it was opened on,
    into the manifest's coverage, failures and notices: one record at a
    time, then the coverage built (and checked) from them."""
    size, digest = m.known[LEDGER]
    fd, info = folder.open(LEDGER)
    try:
        if info.st_size != size:
            raise _damaged("The ledger's length does not match the manifest.", LEDGER)
        data = _read_fd(fd, size, LEDGER)
    finally:
        _close_fd(fd)
    if hashlib.sha256(data).hexdigest() != digest:
        raise _damaged("The ledger's checksum does not match the manifest.", LEDGER)
    parts, n_lists = _ledger_parts(data, size)
    del data
    step()
    found = {"column_lists": n_lists, **{_COUNT_OF[kind]: len(values) for kind, values in parts.items()}}
    if found != m.ledger:
        differ = next(k for k in _LEDGER_COUNTS if found[k] != m.ledger[k])
        raise _damaged(f"The ledger holds {found[differ]:d} record(s) of {differ}, not the {m.ledger[differ]:d} the manifest says.", differ)
    try:
        m.coverage = Coverage(intents=tuple(parts["intent"]), partitions=tuple(parts["partition"]), work=tuple(parts["work"]),
                              discoveries=tuple(parts["discovery"]), witnesses=tuple(parts["witness"]))
    except ValueError as exc:
        # Well formed, but not what its own work gives: a ledger that does
        # not agree with the shared derivation is a damaged archive.
        if "Coverage is inconsistent" in str(exc):
            raise _damaged(clipped(exc)) from None
        raise _malformed(f"The ledger's records do not make a coverage: {clipped(exc)}", ("coverage",)) from None
    if m.complete != m.coverage.complete:
        raise _damaged("The archive's completeness does not match its coverage.")
    m.failures = tuple(parts["failure"])
    m.notices = tuple(parts["notice"])


def _geography_problem(rows_set: StoredSet) -> Optional[str]:
    """The first of :func:`cendat.engine.store.geography_problems` for one
    set, or None."""
    problems = geography_problems([rows_set])
    return problems[0][1] if problems else None


def _attempt_status(record: WorkRecord) -> Optional[int]:
    """The status of the attempt a work record's failure describes, by the
    engine's one rule (:func:`cendat.engine.ledger.failure_status`)."""
    return failure_status(record.attempts)


def _work_problem(record: WorkRecord, target: Any, names: Optional[tuple], joined: set) -> Optional[str]:
    """Why a work record disagrees with itself or with its set, or None.

    * a data or confirmation request asks for the set's columns: unchunked,
      its ``get`` is the set's columns without the geography
      (:func:`cendat.engine.planner.get_names`) and its expectation the
      set's columns, in order; a chunk (a request a join depends on) asks
      for some of them and expects exactly what it asks for, then the
      geography (:func:`cendat.engine.planner.geography_names`); a group
      asks for no names and expects the set's columns;
    * a lookup expects the columns its request makes the reply hold
      (:func:`cendat.engine.checks.lookup_columns`);
    * a join expects the set's columns;
    * the attempt that settled the work (its last, when it was answered or
      found nothing) counted the rows the work did: every row of a reply is
      kept;
    * its failure's status is the status of the attempt it describes."""
    w = record.work
    if record.failure is not None and record.failure.status != _attempt_status(record):
        return f"the failure of {w.id} has status {record.failure.status}, but its attempt had {_attempt_status(record)}"
    last = record.attempts[-1] if record.attempts else None
    if (record.state in ("answered", "empty", "expanded") and record.rows is not None and last is not None
            and last.outcome in ("ok", "empty") and last.rows is not None
            and last.rows != record.rows):
        return f"{w.id} counted {record.rows} row(s), but the attempt that settled it counted {last.rows}"
    req = w.request
    expected = tuple(w.expects.columns)
    if w.kind == "lookup" and req is not None:
        if expected != lookup_columns(req):
            return f"{w.id} expects other columns than its lookup asks for"
        return None
    if names is None:
        return None
    if w.kind == "join":
        return None if expected == names else f"{w.id} expects other columns than its set's"
    if w.kind not in ("data", "confirm") or req is None or req.endpoint != "data":
        return None
    if req.group is not None:
        return None if not req.get and expected == names else f"{w.id} asks for a group but not the set's columns"
    get = tuple(req.get)
    if expected == names:
        return None if get == P.get_names(target, names) else f"{w.id} asks for other columns than its set's, in its order"
    own = set(P.get_names(target, names))
    if (w.id in joined and len(set(get)) == len(get) and all(n in own for n in get)
            and expected == get + P.geography_names(target)):
        return None
    return f"{w.id} asks for or expects other columns than its set's"


def _ledger_problem(coverage: Any, query: Any, plans: list, failures: tuple) -> Optional[str]:
    """The first work record (or top-level failure) that disagrees with
    itself or its set (:func:`_work_problem`), or None."""
    by_id = {pc.id: pc.partition for pc in coverage.partitions}
    joined = {d for r in coverage.work if r.work.kind == "join" for d in r.work.depends_on}
    records = {r.work.id: r for r in coverage.work}
    for record in stepped(coverage.work, 32):
        if record.work.kind == "lookup":
            # A lookup serves a listing, not a partition: checked against
            # itself.
            problem = _work_problem(record, None, None, joined)
            if problem is not None:
                return problem
            continue
        parts = [by_id[pid] for pid in record.work.partitions if pid in by_id]
        if not parts or not 0 <= parts[0].target < len(plans):
            continue
        i = parts[0].target
        columns = plans[i].columns
        names = None if columns is None else tuple(c.name for c in columns)
        problem = _work_problem(record, query.targets[i], names, joined)
        if problem is not None:
            return problem
    for f in failures:
        record = records.get(f.work_id) if f.work_id is not None else None
        if record is not None and f.status != _attempt_status(record):
            return f"the failure of {f.work_id} has status {f.status}, but its attempt had {_attempt_status(record)}"
    return None


def _failure_key(record: Any) -> tuple:
    return (record.kind, record.work_id)


def _derived_problems(result: StoredResult, plans: list) -> Optional[str]:
    """What a loaded result says of itself that its evidence does not give:
    a set's state, its failures; then everything
    :func:`~cendat.engine.ledger.result_problems` checks."""
    for i, (s, p) in enumerate(zip(result.sets, plans)):
        if s.state != p.state:
            return f"set {i} is recorded as {p.state!r}, but its coverage makes it {s.state!r}"
    derived = sorted(map(_failure_key, failure_records(result.coverage, result.query)), key=repr)
    if sorted(map(_failure_key, result.failures), key=repr) != derived:
        return "its failures are not those its coverage gives"
    problems = result_problems(result)
    return problems[0][1] if problems else None


def _stored_problem(result: StoredResult, plans: list) -> Optional[str]:
    """What the folder says of its stored rows, fragments and features that
    they do not agree with: every feature the folder holds is one some row
    uses (so it retains as many as it declares); every geography cell is a
    code; every fragment id appears once."""
    ids: set = set()
    for i, (s, p) in enumerate(zip(result.sets, plans)):
        if s.geometry is not None and s.geometry.unused:
            return (f"set {i} declares {p.features} feature(s), but its rows use {s.geometry.n_features}: "
                    f"{s.geometry.unused} belong to no row")
        problem = _geography_problem(s)
        if problem is not None:
            return f"set {i}: {problem}"
        for f in s.fragments:
            if f.id in ids:
                return f"fragment {f.id} appears twice"
            ids.add(f.id)
    return None


def _load_pacer(m: "_Manifest", manifest_size: int) -> Optional[Pacer]:
    """Size the load's work for the pacer of this context, if any (see
    :func:`load_result`), and make its first report."""
    pacer = current_pacer()
    if pacer is None:
        return None
    data = sum(size for name, (size, _digest) in m.known.items() if name.startswith("sets/"))
    pacer.total = manifest_size + sum(size for size, _digest in m.known.values()) + 2 * data
    # The rows check reads each geography column of each row about twice,
    # and the identifiers once.
    reads = 0
    for p, target in zip(m.plans, m.query.targets):
        reads += (p.n_rows + p.fragment_rows) * (2 * len(target.level.hierarchy) + 1)
    pacer.row_weight = data / reads if reads else 0.0
    pacer.start()
    pacer.step(manifest_size)
    return pacer


def _load(folder: _Folder, mapped: bool) -> StoredResult:
    document, size = _read_manifest(folder)
    m = _parse_manifest(document)
    pacer = _load_pacer(m, size)
    _read_ledger(folder, m)
    if pacer is not None:
        pacer.step()
    query, coverage, known, plans = m.query, m.coverage, m.known, m.plans
    problem = _ledger_problem(coverage, query, plans, m.failures)
    if problem is not None:
        raise _damaged(f"The archive's ledger does not agree with itself: {clipped(problem)}.")
    if pacer is not None:
        pacer.step()
    _read_app(folder, known)  # checked like every file of the inventory; not kept

    # The ids the index names, as the ledger holds them (one string each).
    leaves = {pc.id: pc.id for pc in coverage.partitions if pc.is_leaf}
    works = {w.work.id: w.work.id for w in coverage.work}
    files = ArchiveFiles()
    try:
        sets = []
        for i, p in enumerate(plans):
            pieces, fragments = [], []
            if p.file is not None:
                pieces, fragments = _load_data(files, folder, i, p, known, mapped, leaves, works)
            features = None
            if p.geometry is not None:
                buffer, view = files.add(p.geometry, folder, *known[p.geometry], mapped)
                features = _load_features(buffer, view.nbytes, p.features, p.geometry)
            sets.append(
                StoredSet(
                    target=query.targets[i],
                    columns=p.columns,
                    segments=pieces,
                    fragments=tuple(fragments),
                    state=p.state,  # as recorded; the set's state is computed from the coverage
                    features=features,
                )
            )
        result = StoredResult(
            run_id=m.run_id,
            parent_run_id=m.parent_run_id,
            query=query,
            plan_digest=m.plan_digest,
            catalog_generation=m.catalog_generation,
            started_at=m.started_at,
            finished_at=m.finished_at,
            sets=tuple(sets),
            coverage=coverage,
            failures=m.failures,
            notices=m.notices,
            policy_version=m.policy_version,
            capability_version=m.capability_version,
            policy=m.policy,
            holders=(files,),
            resolution=m.resolution,
        )
        problem = _derived_problems(result, plans) or _stored_problem(result, plans)
        if problem is not None:
            result.close()
            raise _damaged(f"The archive is not what its query and evidence give: {clipped(problem)}.")
    except BaseException:
        files.close()
        raise
    if files._count == 0:  # nothing was read, or no result holds it
        files.close()
    return result


# --------------------------------------------------------------------------
# What an archive says about itself
# --------------------------------------------------------------------------


def _read_app(folder: _Folder, known: dict) -> dict:
    """``{name: bytes}`` of the front end's files the inventory lists, each
    opened once and checked for its length and checksum through that
    handle."""
    out = {}
    for name, (size, digest) in known.items():
        if not name.startswith(APP + "/"):
            continue
        fd, info = folder.open(name)
        try:
            if info.st_size != size:
                raise _damaged("A front end's file has another length than the manifest says.", name)
            data = bytes(_read_fd(fd, size, name))
        finally:
            _close_fd(fd)
        if hashlib.sha256(data).hexdigest() != digest:
            raise _damaged("A front end's file's checksum does not match the manifest.", name)
        out[name[len(APP) + 1:]] = data
    return out


def read_app_files(folder: Any) -> dict:
    """The front end's own files of a saved result (written by
    ``save_result(..., app_files=...)``), ``{name: bytes}`` in the order
    they were given, each checked against the inventory's length and
    checksum. The library never interprets them and **searches nothing in
    them for a key**: the front end is responsible for what it puts there.
    Errors are the loader's (:func:`load_result`): ``file.not_found``,
    ``file.damaged``, and the manifest's own codes."""
    path = _check_folder(folder)
    try:
        with _Folder(path) as handle:
            document, _size = _read_manifest(handle)
            return _read_app(handle, _inventory(document))
    except QueryFileError as exc:
        raise _as_archive_error(exc) from None
    except OSError as exc:
        raise _damaged("The archive could not be read.", type(exc).__name__) from exc


@outside
def archive_info(folder: Any) -> ArchiveInfo:
    """What an archive's manifest says (not verified: no checksum is
    computed), what was measured on disk, and how the inventory compares
    with the folder; see :class:`~cendat.contracts.ArchiveInfo`. Reports any
    leftover folders of an interrupted save; when the archive itself is
    missing, the ``file.not_found`` error lists them."""
    path = _check_folder(folder)
    try:
        with _Folder(path) as handle:
            document, manifest_size = _read_manifest(handle)
    except OSError as exc:  # pragma: no cover - a guard: opening maps its own errors
        raise _damaged("The archive's manifest could not be read.", type(exc).__name__) from exc
    query = _query(document)
    complete = document["complete"]
    if not isinstance(complete, bool):
        raise _malformed("complete is true or false.", ("complete",), complete)
    known = _inventory(document)
    on_disk = manifest_size
    missing, resized, unlisted = [], [], []
    for name, (size, _digest) in known.items():
        try:
            info = os.lstat(path.joinpath(*name.split("/")))
        except OSError:
            missing.append(name)
            continue
        if not stat.S_ISREG(info.st_mode):
            missing.append(name)
            continue
        on_disk += info.st_size
        if info.st_size != size:
            resized.append(name)
    for name in sorted(_safe_listdir(path)):
        if name == MANIFEST or (name == LEDGER and name in known):
            continue
        if name in _ENTRY_RE and os.path.isdir(path / name) and not os.path.islink(path / name):
            for child in sorted(_safe_listdir(path / name)):
                if f"{name}/{child}" not in known:
                    unlisted.append(f"{name}/{child}")
        else:
            unlisted.append(name)
    return ArchiveInfo(
        path=str(path),
        schema=document["schema"],
        query=query,
        created_at=_parse_time(document["created_at"], "created_at"),
        n_rows=_count(document["n_rows"], "n_rows"),
        n_features=_count(document["n_features"], "n_features"),
        bytes_on_disk=on_disk,
        complete=complete,
        leftovers=_leftovers(path),
        declared_bytes=manifest_size + sum(size for size, _ in known.values()),
        inventory_matches=not (missing or resized or unlisted),
        missing_files=tuple(missing),
        resized_files=tuple(resized),
        unlisted_files=tuple(unlisted),
        app_files=tuple((name[len(APP) + 1:], size) for name, (size, _digest) in known.items() if name.startswith(APP + "/")),
    )
