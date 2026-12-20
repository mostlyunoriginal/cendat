"""Saving a result to a folder and loading it again.

:func:`load_result` and :func:`archive_info` are public (exported by
:mod:`cendat.engine`); a front end saves through ``Result.save``. The rest
of this module is internal to engines.

An archive is a folder::

    manifest.json        what the result is: the query, run identifiers and
                         times, the planner-policy and capability-map
                         versions (and the planner policy itself when it
                         is not its version's default), the coverage (ledger, work records and
                         attempts), failures, notices, each set's columns,
                         segments and fragments, counts, and an inventory of
                         the data files with their lengths and SHA-256 sums
    sets/0000.bin        one file per result set that holds rows or
                         fragments: the column buffers of its segments, as
                         the store holds them, each aligned to 8 bytes,
                         little-endian, after an 8-byte signature
    geometry/0000.jsonl  one file per set with boundaries: one feature per
                         line (identifier, bounds, GeoJSON text)

Nothing else belongs in an archive folder.

**Writing** goes to a temporary sibling folder that is renamed into place
when complete. A result the loader would refuse (over one of the limits
below) is refused before anything is published. ``overwrite=True`` replaces
an existing folder only if it is recognisably an archive (see
:func:`is_archive_folder`): it is renamed aside, the new archive is renamed
into place, and the old one's own files are deleted one by one; anything
else found in it leaves it in place as a leftover. A temporary or set-aside
sibling left by an interrupted save is ignored by :func:`load_result` and
reported by :func:`archive_info`, and by the "not found" error when the
archive itself is missing.

**Loading** treats the folder as untrusted. Every file is opened once,
without following a symbolic link (on systems that support it, each path
part is opened relative to its folder's handle, so no part can be swapped
for a link between a check and the open); its size, checksum, signature and
every bound are checked through that handle, and the bytes checked are the
bytes the result reads. Limits are enforced from the manifest before any
data file is read. Every encoding is validated completely before a set is
offered for reading. Nothing is executed. Every failure is a
:class:`~cendat.contracts.QueryFileError`, told apart by issue code:
``file.not_found`` (missing), ``file.damaged`` (a length, checksum,
signature, buffer or count that does not match, an unreadable file, a link
or something that is not a plain file), ``file.newer_schema``,
``query.too_large`` (over the limits), and ``file.malformed``,
``file.unknown_field`` or ``file.missing_field`` for a manifest that cannot
be read. An existing folder that :func:`save_result` will not replace is
``file.exists``.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import mmap
import os
import re
import secrets
import stat
import sys
import threading
from array import array
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from cendat.contracts import (
    ArchiveInfo,
    Feature,
    Issue,
    PlanPolicy,
    QueryError,
    QueryFileError,
    RunStateError,
    load_document,
)
from cendat.contracts.coverage import read_coverage
from cendat.contracts.errors import describe_value
from cendat.contracts.ids import FRAGMENT_ID_RE, PARTITION_ID_RE, RUN_ID_RE, WORK_ID_RE
from cendat.contracts.plan import read_policy
from cendat.contracts.query import MAX_TARGETS, read_issue, read_part, read_query_part
from cendat.contracts.result import MAX_GEOJSON_CHARS, read_column, read_failure

from .ledger import rows_problems
from .store import (
    DICT_MAX,
    INT32_NULL,
    INT64_NULL,
    DictColumn,
    IntColumn,
    Segment,
    StoredFragment,
    StoredResult,
    StoredSet,
    TextColumn,
)

ARCHIVE_SCHEMA = 1
ARCHIVE_KIND = "cendat-result"
MANIFEST = "manifest.json"
SIGNATURE = b"CENDAT\x00\x01"

# --------------------------------------------------------------------------
# Limits. The loader refuses an archive past any of them (``query.too_large``)
# before it commits memory to it, and the writer refuses to publish one.
# --------------------------------------------------------------------------

#: The manifest is read whole and parsed: it holds the ledger, the columns
#: and the dictionaries, which stay well under this for any result the run
#: budgets allow.
MAX_MANIFEST_BYTES = 256 * 1024 * 1024
#: One data file and one geometry file per target, and a query has at most
#: ``MAX_TARGETS`` targets.
MAX_FILES = 2 * MAX_TARGETS
#: The data files together. A loaded result holds them in memory (or maps
#: them); four times the default budget of retained bytes (4 GiB).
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

_FILE_RE = re.compile(r"(sets/[0-9]{4,6}\.bin|geometry/[0-9]{4,6}\.jsonl)")
_ENTRY_RE = {"sets": re.compile(r"[0-9]{4,6}\.bin"), "geometry": re.compile(r"[0-9]{4,6}\.jsonl")}
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_ITEMSIZE = {"B": 1, "H": 2, "I": 4, "Q": 8, "i": 4, "q": 8}
_TOP = (
    "schema", "kind", "created_at", "query", "run_id", "parent_run_id", "started_at", "finished_at",
    "plan_digest", "catalog_generation", "policy_version", "capability_version", "coverage",
    "failures", "notices", "sets", "n_rows", "n_features", "complete", "files",
)  # fmt: skip
#: Written only when set: the planner policy, when it is not the default
#: policy of its version.
_TOP_OPTIONAL = ("policy",)
_CHUNK = 1 << 20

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
    return parsed.astimezone(timezone.utc)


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
        raise QueryFileError(tuple(_issue("file.unknown_field", f"Unknown field {k!r}.", k, where + (k,)) for k in unknown[:20]))
    missing = [k for k in required if k not in value]
    if missing:
        raise QueryFileError(tuple(_issue("file.missing_field", f"Missing field {k!r}.", k, where + (k,)) for k in missing))
    return value


def _list(value: Any, where: tuple) -> list:
    if not isinstance(value, list):
        raise _malformed(f"{'.'.join(map(str, where))} is a list.", where)
    return value


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------


class _Writer:
    """Lays out column buffers in one data file and records where each is.
    With ``handle=None`` it only counts, for the size estimate."""

    def __init__(self, handle: Any = None) -> None:
        self.handle = handle
        self.pos = 0
        self._write(SIGNATURE)

    def _write(self, data: Any) -> None:
        mv = memoryview(data).cast("B")
        if self.handle is not None:
            self.handle.write(mv)
        self.pos += mv.nbytes

    def buffer(self, data: Any, typecode: Optional[str] = None) -> dict:
        pad = (-self.pos) % 8
        if pad:
            self._write(b"\x00" * pad)
        offset = self.pos
        if typecode is not None and sys.byteorder != "little":  # pragma: no cover - little-endian targets
            data = array(typecode, data)
            data.byteswap()
        self._write(data)
        if typecode is None:
            return {"offset": offset, "length": memoryview(data).nbytes}
        return {"offset": offset, "type": typecode, "count": len(data)}

    def column(self, column: Any) -> dict:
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

    def segment(self, segment: Segment) -> dict:
        return {
            "partition": segment.partition,
            "work": segment.work,
            "n_rows": segment.n_rows,
            "columns": [self.column(c) for c in segment.columns],
        }


def _typecode(buffer: Any) -> str:
    if isinstance(buffer, array):
        return buffer.typecode
    return memoryview(buffer).format


def _set_payload(rows_set: StoredSet, writer: _Writer) -> dict:
    return {
        "segments": [writer.segment(s) for s in rows_set.segments],
        "fragments": [
            {
                "id": f.id,
                "work": f.work_id,
                "partition": f.partition,
                "columns": [c.to_json() for c in f.columns],
                "segment": writer.segment(f.segment),
            }
            for f in rows_set.fragments
        ],
    }


def _feature_lines(rows_set: StoredSet) -> list:
    if rows_set.geometry is None:
        return []
    return [
        json.dumps({"geoid": f.geoid, "bounds": list(f.bounds), "geojson": f.geojson}, separators=(",", ":"), ensure_ascii=False)
        .encode("utf-8")
        + b"\n"
        for f in rows_set.geometry.features()
    ]


def _manifest(result: StoredResult, sets: list, files: list, created_at: datetime) -> dict:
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
        "coverage": result.coverage.to_json(),
        "failures": [f.to_json() for f in result.failures],
        "notices": [n.to_json() for n in result.notices],
        "sets": sets,
        "n_rows": sum(s.n_rows for s in result.sets),
        "n_features": sum(s.geometry.n_features for s in result.sets if s.geometry is not None),
        "complete": result.complete,
        "files": files,
    }


def _set_entry(i: int, rows_set: StoredSet, payload: Optional[dict], data_file: Optional[str], geometry_file: Optional[str]) -> dict:
    return {
        "target": i,
        "columns": None if rows_set.columns is None else [c.to_json() for c in rows_set.columns],
        "state": rows_set.state,
        "n_rows": rows_set.n_rows,
        "file": data_file,
        "segments": payload["segments"] if payload else [],
        "fragments": payload["fragments"] if payload else [],
        "geometry": None
        if rows_set.geometry is None
        else {"file": geometry_file, "features": rows_set.geometry.n_features},
    }


def estimate_archive_bytes(result: StoredResult) -> int:
    """The size an archive of ``result`` would take, before anything is
    written: data files exactly, the manifest closely."""
    with result._reading():  # a concurrent close cannot release the rows mid-way
        return _estimate(result)


def _estimate(result: StoredResult) -> int:
    total = 0
    sets = []
    files = []
    for i, s in enumerate(result.sets):
        payload = None
        data_file = geometry_file = None
        if s.segments or s.fragments:
            writer = _Writer()
            payload = _set_payload(s, writer)
            total += writer.pos
            data_file = f"sets/{i:04d}.bin"
            files.append({"path": data_file, "bytes": writer.pos, "sha256": "0" * 64})
        lines = _feature_lines(s)
        if s.geometry is not None:
            geometry_file = f"geometry/{i:04d}.jsonl"
            size = sum(len(x) for x in lines)
            total += size
            files.append({"path": geometry_file, "bytes": size, "sha256": "0" * 64})
        sets.append(_set_entry(i, s, payload, data_file, geometry_file))
    manifest = _manifest(result, sets, files, datetime.now(timezone.utc))
    return total + len(json.dumps(manifest, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _write_file(path: Path, chunks: Any) -> tuple:
    digest = hashlib.sha256()
    size = 0
    with open(path, "wb") as f:
        for chunk in chunks:
            f.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        f.flush()
        os.fsync(f.fileno())
    return size, digest.hexdigest()


class _HashingFile:
    def __init__(self, handle: Any) -> None:
        self.handle = handle
        self.digest = hashlib.sha256()

    def write(self, data: Any) -> None:
        self.handle.write(data)
        self.digest.update(data)


def save_result(result: StoredResult, folder: Any, *, overwrite: bool = False) -> ArchiveInfo:
    """Write ``result`` to ``folder`` (see the module docstring).

    An existing folder raises ``QueryFileError`` (``file.exists``) unless
    ``overwrite``; with ``overwrite`` it is replaced only if
    :func:`is_archive_folder` recognises it, and is otherwise refused with
    the same code and left untouched. A result past the loader's limits is
    refused (``query.too_large``) and nothing is published."""
    with result._reading():  # a concurrent close cannot release the rows mid-way
        return _save(result, folder, overwrite)


def _check_publishable(result: StoredResult) -> None:
    rows = sum(s.n_rows + sum(f.n_rows for f in s.fragments) for s in result.sets)
    if rows > MAX_ROWS:
        raise _too_large(f"This result has more rows than an archive holds ({MAX_ROWS:,}).", rows)
    features = sum(s.geometry.n_features for s in result.sets if s.geometry is not None)
    if features > MAX_FEATURES:
        raise _too_large(f"This result has more features than an archive holds ({MAX_FEATURES:,}).", features)
    n_files = sum((1 if (s.segments or s.fragments) else 0) + (1 if s.geometry is not None else 0) for s in result.sets)
    if n_files > MAX_FILES:
        raise _too_large(f"This result needs more files than an archive holds ({MAX_FILES:,}).", n_files)


def _save(result: StoredResult, folder: Any, overwrite: bool) -> ArchiveInfo:
    target = Path(os.fspath(folder)).absolute()
    parent = target.parent
    if not parent.is_dir():
        raise QueryFileError(_issue("file.not_found", "The folder to save in does not exist.", str(parent)))
    exists = os.path.lexists(target)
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
    _check_publishable(result)
    token = secrets.token_hex(4)
    tmp = parent / f".{target.name}.tmp-{token}"
    tmp.mkdir()
    try:
        (tmp / "sets").mkdir()
        (tmp / "geometry").mkdir()
        sets = []
        files = []
        data_bytes = geometry_bytes = 0
        for i, s in enumerate(result.sets):
            payload = None
            data_file = geometry_file = None
            if s.segments or s.fragments:
                data_file = f"sets/{i:04d}.bin"
                with open(tmp / data_file, "wb") as handle:
                    hashing = _HashingFile(handle)
                    writer = _Writer(hashing)
                    payload = _set_payload(s, writer)
                    handle.flush()
                    os.fsync(handle.fileno())
                data_bytes += writer.pos
                if data_bytes > MAX_DATA_BYTES:
                    raise _too_large(f"This result's data files would pass {MAX_DATA_BYTES:,} bytes.", data_bytes)
                files.append({"path": data_file, "bytes": writer.pos, "sha256": hashing.digest.hexdigest()})
            if s.geometry is not None:
                geometry_file = f"geometry/{i:04d}.jsonl"
                lines = _feature_lines(s)
                longest = max(map(len, lines), default=0)
                if longest > MAX_GEOMETRY_LINE:
                    raise _too_large(f"A feature of set {i} is longer than an archive holds ({MAX_GEOMETRY_LINE:,} bytes).", longest)
                size, digest = _write_file(tmp / geometry_file, lines)
                geometry_bytes += size
                if geometry_bytes > MAX_GEOMETRY_BYTES:
                    raise _too_large(f"This result's boundaries would pass {MAX_GEOMETRY_BYTES:,} bytes.", geometry_bytes)
                files.append({"path": geometry_file, "bytes": size, "sha256": digest})
            sets.append(_set_entry(i, s, payload, data_file, geometry_file))
        manifest = _manifest(result, sets, files, datetime.now(timezone.utc))
        text = json.dumps(manifest, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(text) > MAX_MANIFEST_BYTES:
            raise _too_large(f"This result's manifest would pass {MAX_MANIFEST_BYTES:,} bytes.", len(text))
        _write_file(tmp / MANIFEST, [text])
        if exists:
            old = parent / f".{target.name}.old-{token}"
            os.rename(target, old)
            try:
                os.rename(tmp, target)
            except OSError:
                os.rename(old, target)
                raise
            _remove_archive(old, old_entries)
        else:
            try:
                os.rename(tmp, target)
            except OSError:
                raise QueryFileError(_issue("file.exists", "The archive folder appeared while saving; nothing was replaced.", str(target))) from None
    except BaseException:
        _remove_archive(tmp, None)
        raise
    return archive_info(target)


def is_archive_folder(path: Any, *, entries: bool = False) -> Any:
    """Whether ``path`` is recognisably a result archive, the test
    ``overwrite=True`` applies before replacing a folder.

    It is when it is a folder (not a link) holding a ``manifest.json`` (a
    plain file within the manifest limit) whose ``kind`` is
    ``"cendat-result"`` and whose ``schema`` is a positive whole number, and
    nothing that the archive format does not itself create: besides the
    manifest, only the folders ``sets`` and ``geometry`` (not links), holding
    only plain files named ``NNNN.bin`` and ``NNNN.jsonl``. The checksums are
    not verified: a damaged archive can still be replaced.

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
    except (OSError, QueryError):
        return None if entries else False
    schema = document.get("schema")
    if document.get("kind") != ARCHIVE_KIND or not isinstance(schema, int) or isinstance(schema, bool) or schema < 1:
        return None if entries else False
    return found + folders if entries else True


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
            for name in (MANIFEST, *(f"{d}/{c}" for d in _ENTRY_RE for c in _safe_listdir(folder / d) if _ENTRY_RE[d].fullmatch(c))):
                known.append(name)
            known += list(_ENTRY_RE)
    for name in sorted(known, key=lambda n: (n in _ENTRY_RE, n)):
        target = folder / name
        try:
            if name in _ENTRY_RE:
                os.rmdir(target)
            elif stat.S_ISREG(os.lstat(target).st_mode):
                os.remove(target)
        except OSError:
            pass
    try:
        os.rmdir(folder)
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


def _check_folder(folder: Any) -> Path:
    path = Path(os.fspath(folder)).absolute()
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

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self) -> "_Folder":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def open(self, relative: str) -> tuple:
        """``(file descriptor, stat)`` of a plain file of the folder, opened
        once and checked through its handle."""
        parts = relative.split("/")
        try:
            fd = self._open_at(parts) if self.fd is not None else self._open_by_path(parts)
        except FileNotFoundError:
            raise QueryFileError(_issue("file.not_found", f"{relative} is missing from the archive.", relative)) from None
        except OSError:
            raise _damaged(f"{relative} cannot be opened as a plain file of the archive (a link, a folder, or unreadable).", relative) from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise _damaged(f"{relative} is not a plain file.", relative)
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


def _read_fd(fd: int, size: int, relative: str) -> bytearray:
    """Exactly ``size`` bytes from ``fd``, refusing a file that is shorter
    or longer than that now (it changed after it was measured)."""
    buffer = bytearray(size)
    view = memoryview(buffer)
    with os.fdopen(fd, "rb", buffering=0, closefd=False) as f:
        pos = 0
        while pos < size:
            got = f.readinto(view[pos:])
            if not got:
                raise _damaged(f"{relative} is shorter than the manifest says.", relative)
            pos += got
        if f.read(1):
            raise _damaged(f"{relative} is longer than the manifest says.", relative)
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
        with os.fdopen(fd, "rb", buffering=0, closefd=False) as f:
            data = bytearray()
            while len(data) <= MAX_MANIFEST_BYTES:
                chunk = f.read(min(_CHUNK, MAX_MANIFEST_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data += chunk
    finally:
        os.close(fd)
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
    if document.get("kind") != ARCHIVE_KIND:
        raise _malformed("This folder does not hold a cendat result archive.", ("kind",), document.get("kind"))
    return _fields(document, (), _TOP, _TOP_OPTIONAL), len(data)


def _query(document: dict) -> Any:
    return read_query_part(document["query"], ("query",))


def _inventory(document: dict) -> dict:
    """The inventory, checked for shape and limits: ``{path: (bytes,
    sha256)}`` in listed order."""
    inventory = _list(document["files"], ("files",))
    if len(inventory) > MAX_FILES:
        raise _too_large(f"An archive has at most {MAX_FILES:,} data files.", len(inventory))
    known: dict = {}
    data_bytes = geometry_bytes = 0
    for k, entry in enumerate(inventory):
        entry = _fields(entry, ("files", k), ("path", "bytes", "sha256"))
        name = entry["path"]
        if not isinstance(name, str) or _FILE_RE.fullmatch(name) is None:
            raise _malformed("An archive file is named sets/NNNN.bin or geometry/NNNN.jsonl.", ("files", k, "path"), name)
        size = _count(entry["bytes"], "files.bytes")
        digest = entry["sha256"]
        if not isinstance(digest, str) or _SHA_RE.fullmatch(digest) is None:
            raise _malformed("A file's sha256 is 64 hexadecimal digits.", ("files", k, "sha256"), digest)
        if name in known:
            raise _malformed("A data file is listed twice.", ("files", k, "path"), name)
        if name.startswith("sets/"):
            data_bytes += size
        else:
            geometry_bytes += size
        known[name] = (size, digest)
    if data_bytes > MAX_DATA_BYTES:
        raise _too_large(f"An archive's data files hold at most {MAX_DATA_BYTES:,} bytes.", data_bytes)
    if geometry_bytes > MAX_GEOMETRY_BYTES:
        raise _too_large(f"An archive's boundaries hold at most {MAX_GEOMETRY_BYTES:,} bytes.", geometry_bytes)
    return known


class _Plan:
    """What the manifest says about one set, checked for shape: what to
    read and what it must hold."""

    __slots__ = ("columns", "state", "n_rows", "file", "segments", "fragments", "geometry", "features")


def _plan_sets(document: dict, n_targets: int, known: dict) -> list:
    sets_doc = _list(document["sets"], ("sets",))
    if len(sets_doc) != n_targets:
        raise _damaged("The archive has one set per target of its query.", len(sets_doc))
    plans = []
    referenced: set = set()
    rows = features = 0
    for i, entry in enumerate(sets_doc):
        entry = _fields(entry, ("sets", i), ("target", "columns", "state", "n_rows", "file", "segments", "fragments", "geometry"))
        if entry["target"] != i or isinstance(entry["target"], bool):
            raise _malformed("Sets are listed in target order.", ("sets", i, "target"), entry["target"])
        p = _Plan()
        cols = entry["columns"]
        p.columns = None if cols is None else tuple(read_part(read_column, c, ("sets", i, "columns", j)) for j, c in enumerate(_list(cols, ("sets", i, "columns"))))
        if p.columns is not None and [c.index for c in p.columns] != list(range(len(p.columns))):
            raise _damaged("A set's columns are numbered in order.")
        if p.columns is not None and len({(c.name, c.occurrence) for c in p.columns}) != len(p.columns):
            raise _damaged("A set names a column and occurrence twice.")
        p.state = entry["state"]
        if p.state not in ("data", "empty", "partial", "unresolved"):
            raise _malformed("A set's state is data, empty, partial or unresolved.", ("sets", i, "state"), p.state)
        p.n_rows = _count(entry["n_rows"], "n_rows")
        p.segments = _list(entry["segments"], ("sets", i, "segments"))
        p.fragments = _list(entry["fragments"], ("sets", i, "fragments"))
        p.file = entry["file"]
        if p.segments or p.fragments:
            if not isinstance(p.file, str) or p.file not in known or not p.file.startswith("sets/"):
                raise _damaged("A set's data file is not in the inventory.", p.file)
        elif p.file is not None:
            raise _damaged("A set with no rows or fragments names a data file.", p.file)
        if p.columns is None and p.segments:
            raise _damaged("A set whose columns were never learned has rows.")
        declared = 0
        for k, sd in enumerate(p.segments):
            declared += _count(sd.get("n_rows") if isinstance(sd, dict) else None, f"sets[{i}].segments[{k}].n_rows")
        if declared != p.n_rows:
            raise _damaged("A set's row count does not match its segments.", p.n_rows)
        rows += p.n_rows
        for k, fd in enumerate(p.fragments):
            seg = fd.get("segment") if isinstance(fd, dict) else None
            rows += _count(seg.get("n_rows") if isinstance(seg, dict) else None, f"sets[{i}].fragments[{k}].segment.n_rows")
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
    unused = [n for n in known if n not in referenced]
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
                buffer: Any = mmap.mmap(fd, size, access=mmap.ACCESS_READ)
            else:
                buffer = _read_fd(fd, size, name)
        finally:
            os.close(fd)
        self._buffers[name] = buffer
        view = memoryview(buffer)
        self._views.append(view)
        if not mapped:
            view = view.toreadonly()
            self._views.append(view)
        h = hashlib.sha256()
        for k in range(0, size, _CHUNK):
            h.update(view[k:k + _CHUNK])
        if h.hexdigest() != digest:
            raise _damaged("A data file's checksum does not match the manifest.", name)
        return buffer, view

    def view(self, base: memoryview, offset: int, nbytes: int, typecode: Optional[str]) -> Any:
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
        for v in reversed(self._views):
            v.release()
        self._views.clear()
        for b in self._buffers.values():
            if isinstance(b, mmap.mmap):
                b.close()
        self._buffers.clear()


#: The name earlier versions gave the holder of a loaded archive's files.
MappedFiles = ArchiveFiles


class _Layout:
    """Where the next buffer of a data file must start. The writer lays the
    buffers out one after another in a fixed order (each segment's columns
    in order, then each fragment's), each aligned to 8 bytes, and the file
    ends with the last one: so a buffer that overlaps another, leaves a gap
    or is declared with another width or count than was written is found."""

    __slots__ = ("pos",)

    def __init__(self) -> None:
        self.pos = len(SIGNATURE)

    def take(self, offset: int, nbytes: int, where: str) -> None:
        expected = self.pos + (-self.pos) % 8
        if offset != expected:
            raise _damaged(f"{where} is not where the buffer before it ends.", offset)
        self.pos = offset + nbytes

    def end(self, size: int, name: str) -> None:
        if self.pos != size:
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
            raise _damaged(f"{where} has {count} entries, not {n}.", count)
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
    for e in ends:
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
        return DictColumn(tuple(values), codes)
    if kind == "int":
        desc = _fields(desc, (where,), ("kind", "data"))
        data = _section(files, base, desc["data"], ("i", "q"), n, where + ".data", layout)
        return IntColumn(data, INT32_NULL if data.itemsize == 4 else INT64_NULL)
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
        return TextColumn(ends, blob, null_bit)
    raise _malformed(f"{where} names an unknown column layout.", (where,), kind)


def _load_segment(files: ArchiveFiles, base: memoryview, desc: Any, width: int, where: str, layout: _Layout) -> Segment:
    desc = _fields(desc, (where,), ("partition", "work", "n_rows", "columns"))
    n = _count(desc["n_rows"], where + ".n_rows")
    cols = desc["columns"]
    if not isinstance(cols, list) or len(cols) != width:
        raise _damaged(f"{where} has {len(cols) if isinstance(cols, list) else 'no'} columns, not {width}.")
    if width == 0 and n:
        raise _damaged(f"{where} declares {n} rows and no column to hold them.", n)
    partition, work = desc["partition"], desc["work"]
    if not isinstance(partition, str) or PARTITION_ID_RE.fullmatch(partition) is None or not isinstance(work, str) or WORK_ID_RE.fullmatch(work) is None:
        raise _malformed(f"{where} names its partition and work.", (where,))
    columns = tuple(_load_column(files, base, c, n, f"{where}.columns[{j}]", layout) for j, c in enumerate(cols))
    return Segment(columns, n, partition, work, holder=files)


def _load_features(buffer: Any, size: int, declared: int, name: str) -> dict:
    """The features of one verified geometry file. Each line is found
    within :data:`MAX_GEOMETRY_LINE` bytes of its start, so no oversized line
    is ever copied out; identifiers are unique; every feature is a usable
    geometry; there are as many as the manifest declares."""
    features: dict = {}
    pos = 0
    k = 0
    while pos < size:
        end = buffer.find(b"\n", pos, min(size, pos + MAX_GEOMETRY_LINE + 1))
        if end < 0:
            if size - pos > MAX_GEOMETRY_LINE:
                raise _too_large("A feature is larger than the archive allows.", name)
            raise _damaged(f"The last feature of {name} has no line end.", name)
        line = bytes(buffer[pos:end])
        pos = end + 1
        k += 1
        if k > declared:
            raise _damaged(f"{name} holds more features than the manifest says.", name)
        try:
            obj = _fields(load_document(line, limit_bytes=MAX_GEOMETRY_LINE, what="feature"), (name, k), ("geoid", "bounds", "geojson"))
            bounds = obj["bounds"]
            if not isinstance(bounds, list):
                raise ValueError("bounds are a list")
            feature = Feature(geoid=obj["geoid"], geojson=obj["geojson"], bounds=tuple(bounds))
        except (QueryError, ValueError, TypeError):
            raise _damaged(f"Feature {k} of {name} is not a usable boundary.", name) from None
        if feature.geoid in features:
            raise _damaged(f"Feature {k} of {name} repeats an identifier.", feature.geoid)
        features[feature.geoid] = feature
    if k != declared:
        raise _damaged(f"{name} holds fewer features than the manifest says.", name)
    return features


def load_result(folder: Any, *, map_files: bool = False) -> StoredResult:
    """Read a saved result back, treating the folder as untrusted (see the
    module docstring).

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
    try:
        with _Folder(path) as handle:
            return _load(handle, bool(map_files))
    except QueryFileError as exc:
        raise _as_archive_error(exc) from None
    except QueryError as exc:  # pragma: no cover - a guard: contract values read here raise QueryFileError
        raise QueryFileError(tuple(_issue("file.malformed", i.message, i.value, i.path) for i in exc.issues)) from exc
    except OSError as exc:
        raise _damaged("The archive could not be read.", type(exc).__name__) from exc
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, UnicodeError, RecursionError) as exc:
        # every check above is explicit; this is the last guard of the contract
        raise _damaged("The archive holds something this version cannot read.", type(exc).__name__) from exc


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


def _load(folder: _Folder, mapped: bool) -> StoredResult:
    document, _size = _read_manifest(folder)
    query = _query(document)
    coverage = read_part(read_coverage, document["coverage"], ("coverage",))
    _parse_time(document["created_at"], "created_at")
    run_id, parent_run_id, plan_digest = _ids(document)
    started_at = _parse_time(document["started_at"], "started_at")
    finished_at = _parse_time(document["finished_at"], "finished_at")
    catalog_generation = _count(document["catalog_generation"], "catalog_generation")
    policy_version = _count(document["policy_version"], "policy_version")
    capability_version = _count(document["capability_version"], "capability_version")
    policy = PlanPolicy(version=policy_version) if "policy" not in document else read_part(read_policy, document["policy"], ("policy",))
    if policy.version != policy_version:
        raise _damaged("The archive's planner policy does not have its policy version.")
    if not isinstance(document["complete"], bool):
        raise _malformed("complete is true or false.", ("complete",), document["complete"])
    if document["complete"] != coverage.complete:
        raise _damaged("The archive's completeness does not match its coverage.")
    failures = tuple(read_part(read_failure, f, ("failures", k)) for k, f in enumerate(_list(document["failures"], ("failures",))))
    notices = tuple(read_part(read_issue, n, ("notices", k)) for k, n in enumerate(_list(document["notices"], ("notices",))))
    known = _inventory(document)
    plans = _plan_sets(document, len(query.targets), known)

    leaves = {pc.id for pc in coverage.partitions if pc.is_leaf}
    files = ArchiveFiles()
    try:
        sets = []
        for i, p in enumerate(plans):
            segments, fragments = [], []
            if p.file is not None:
                _buffer, base = files.add(p.file, folder, *known[p.file], mapped)
                if bytes(base[: len(SIGNATURE)]) != SIGNATURE:
                    raise _damaged("A data file does not begin with the archive signature.", p.file)
                width = len(p.columns or ())
                layout = _Layout()
                for k, sd in enumerate(p.segments):
                    seg = _load_segment(files, base, sd, width, f"sets[{i}].segments[{k}]", layout)
                    if seg.partition not in leaves:
                        raise _damaged("A segment belongs to a partition that is not a leaf of the ledger.", seg.partition)
                    segments.append(seg)
                for k, fd in enumerate(p.fragments):
                    fd = _fields(fd, ("sets", i, "fragments", k), ("id", "work", "partition", "columns", "segment"))
                    fcols = tuple(
                        read_part(read_column, c, ("sets", i, "fragments", k, "columns", j))
                        for j, c in enumerate(_list(fd["columns"], ("sets", i, "fragments", k, "columns")))
                    )
                    if [c.index for c in fcols] != list(range(len(fcols))):
                        raise _damaged("A fragment's columns are numbered in order.")
                    fid, work, partition = fd["id"], fd["work"], fd["partition"]
                    if (
                        not isinstance(fid, str) or FRAGMENT_ID_RE.fullmatch(fid) is None
                        or not isinstance(work, str) or WORK_ID_RE.fullmatch(work) is None
                        or not isinstance(partition, str) or PARTITION_ID_RE.fullmatch(partition) is None
                    ):  # fmt: skip
                        raise _malformed("A fragment names its id, its work and its partition.", ("sets", i, "fragments", k), fid)
                    seg = _load_segment(files, base, fd["segment"], len(fcols), f"sets[{i}].fragments[{k}]", layout)
                    fragments.append(StoredFragment(work, partition, fcols, seg, id=fid))
                layout.end(base.nbytes, p.file)
            features = None
            if p.geometry is not None:
                buffer, view = files.add(p.geometry, folder, *known[p.geometry], mapped)
                features = _load_features(buffer, view.nbytes, p.features, p.geometry)
            sets.append(
                StoredSet(
                    target=query.targets[i],
                    columns=p.columns,
                    segments=segments,
                    fragments=tuple(fragments),
                    state=p.state,
                    features=features,
                )
            )
        result = StoredResult(
            run_id=run_id,
            parent_run_id=parent_run_id,
            query=query,
            plan_digest=plan_digest,
            catalog_generation=catalog_generation,
            started_at=started_at,
            finished_at=finished_at,
            sets=tuple(sets),
            coverage=coverage,
            failures=failures,
            notices=notices,
            policy_version=policy_version,
            capability_version=capability_version,
            policy=policy,
            holders=(files,),
        )
        problems = rows_problems(result)
        if problems:
            result.close()
            raise _damaged(f"The archive's rows disagree with its ledger: {problems[0][1]}.")
    except BaseException:
        files.close()
        raise
    if files._count == 0:  # nothing was read, or no result holds it
        files.close()
    return result


# --------------------------------------------------------------------------
# What an archive says about itself
# --------------------------------------------------------------------------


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
        if name == MANIFEST:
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
    )

