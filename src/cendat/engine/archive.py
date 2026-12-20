"""Saving a result to a folder and loading it again.

An archive is a folder::

    manifest.json        what the result is: the query, run identifiers and
                         times, the planner-policy and capability-map
                         versions, the coverage (ledger, work records and
                         attempts), failures, notices, each set's columns,
                         segments and fragments, counts, and an inventory of
                         the data files with their lengths and SHA-256 sums
    sets/0000.bin        one file per result set that holds rows or
                         fragments: the column buffers of its segments, as
                         the store holds them, each aligned to 8 bytes,
                         little-endian, after an 8-byte signature
    geometry/0000.jsonl  one file per set with boundaries: one feature per
                         line (identifier, bounds, GeoJSON text)

Writing goes to a temporary sibling folder that is renamed into place when
complete. ``overwrite=True`` renames an existing archive aside first and
deletes it afterwards (a non-empty folder cannot be replaced in one step on
Windows). A temporary or set-aside sibling left by an interrupted save is
ignored by :func:`load_result` and reported by :func:`archive_info`.

:func:`load_result` treats the folder as untrusted. It checks the schema,
sizes, the number of files and every checksum; it executes nothing; no path
may leave the folder, through a symbolic link or otherwise. Its failures are
told apart by issue code: ``file.not_found`` (missing), ``file.damaged``
(a length, checksum or buffer that does not match), ``file.newer_schema``,
``query.too_large`` (over the limits), and ``file.malformed``,
``file.unknown_field`` or ``file.missing_field`` for a manifest that cannot
be read. All are raised as :class:`~cendat.contracts.QueryFileError`.

A loaded result reads its rows from memory maps of its data files and holds
them open until ``Result.close()``. A result that shares those rows (a retry
of it) keeps them open until it is closed too.
"""

from __future__ import annotations

import hashlib
import json
import mmap
import os
import re
import secrets
import shutil
import stat
import sys
import threading
from array import array
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from cendat.contracts import (
    ArchiveInfo,
    Column,
    load_document,
    Coverage,
    FailureRecord,
    Feature,
    Issue,
    Query,
    QueryError,
    QueryFileError,
    RunStateError,
)
from cendat.contracts.errors import describe_value
from cendat.contracts.ids import FRAGMENT_ID_RE

from .ledger import rows_problems

from .store import (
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
#: Limits on what ``load_result`` accepts.
MAX_MANIFEST_BYTES = 256 * 1024 * 1024
MAX_FILES = 10_000
MAX_GEOMETRY_LINE = 64 * 1024 * 1024
_FILE_RE = re.compile(r"(sets/[0-9]{4,6}\.bin|geometry/[0-9]{4,6}\.jsonl)")
_TYPECODES = {"B": 1, "H": 2, "I": 4, "Q": 8, "i": 4, "q": 8}
_KNOWN_TOP = {
    "schema", "kind", "created_at", "query", "run_id", "parent_run_id", "started_at", "finished_at",
    "plan_digest", "catalog_generation", "policy_version", "capability_version", "coverage",
    "failures", "notices", "sets", "n_rows", "n_features", "complete", "files",
}  # fmt: skip


def _issue(code: str, message: str, value: Any = None, path: tuple = ()) -> Issue:
    return Issue(code=code, message=message, field="file", path=path, value=None if value is None else describe_value(value))


def _damaged(message: str, value: Any = None) -> QueryFileError:
    return QueryFileError(_issue("file.damaged", message, value))


def _malformed(message: str, path: tuple = (), value: Any = None) -> QueryFileError:
    return QueryFileError(_issue("file.malformed", message, value, path))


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
    """Write ``result`` to ``folder`` (see the module docstring). An existing
    folder raises ``QueryError`` (``file.exists``) unless ``overwrite``."""
    with result._reading():  # a concurrent close cannot release the rows mid-way
        return _save(result, folder, overwrite)


def _save(result: StoredResult, folder: Any, overwrite: bool) -> ArchiveInfo:
    target = Path(os.fspath(folder)).absolute()
    parent = target.parent
    if not parent.is_dir():
        raise QueryFileError(_issue("file.not_found", "The folder to save in does not exist.", str(parent)))
    exists = os.path.lexists(target)
    if exists and not overwrite:
        raise QueryError(_issue("file.exists", "The archive folder already exists; pass overwrite=True to replace it.", str(target)))
    if exists and (os.path.islink(target) or not target.is_dir()):
        raise QueryError(_issue("file.exists", "Only an archive folder can be replaced, not a file or a link.", str(target)))
    token = secrets.token_hex(4)
    tmp = parent / f".{target.name}.tmp-{token}"
    tmp.mkdir()
    try:
        (tmp / "sets").mkdir()
        (tmp / "geometry").mkdir()
        sets = []
        files = []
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
                files.append({"path": data_file, "bytes": writer.pos, "sha256": hashing.digest.hexdigest()})
            if s.geometry is not None:
                geometry_file = f"geometry/{i:04d}.jsonl"
                size, digest = _write_file(tmp / geometry_file, _feature_lines(s))
                files.append({"path": geometry_file, "bytes": size, "sha256": digest})
            sets.append(_set_entry(i, s, payload, data_file, geometry_file))
        manifest = _manifest(result, sets, files, datetime.now(timezone.utc))
        text = json.dumps(manifest, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        _write_file(tmp / MANIFEST, [text])
        if exists:
            old = parent / f".{target.name}.old-{token}"
            os.rename(target, old)
            try:
                os.rename(tmp, target)
            except OSError:
                os.rename(old, target)
                raise
            shutil.rmtree(old, ignore_errors=True)
        else:
            try:
                os.rename(tmp, target)
            except OSError:
                raise QueryError(_issue("file.exists", "The archive folder appeared while saving; nothing was replaced.", str(target))) from None
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return archive_info(target)


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


def _leftovers(folder: Path) -> tuple:
    pattern = re.compile(r"\." + re.escape(folder.name) + r"\.(tmp|old)-[0-9a-f]+")
    try:
        names = sorted(os.listdir(folder.parent))
    except OSError:
        return ()
    return tuple(str(folder.parent / n) for n in names if pattern.fullmatch(n))


def _safe_file(folder: Path, relative: str) -> Path:
    """The path of an inventory entry, refusing anything that is not a plain
    file inside the folder."""
    if not isinstance(relative, str) or _FILE_RE.fullmatch(relative) is None:
        raise _malformed("An archive file is named sets/NNNN.bin or geometry/NNNN.jsonl.", ("files",), relative)
    path = folder
    for part in relative.split("/"):
        path = path / part
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            raise QueryFileError(_issue("file.not_found", "A data file of the archive is missing.", relative)) from None
        if stat.S_ISLNK(info.st_mode):
            raise _damaged("An archive may not contain symbolic links.", relative)
    if not stat.S_ISREG(info.st_mode):
        raise _damaged("An archive data file is not a regular file.", relative)
    return path


def _check_folder(folder: Any) -> Path:
    path = Path(os.fspath(folder)).absolute()
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise QueryFileError(_issue("file.not_found", "There is no archive at this path.", str(path))) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise QueryFileError(_issue("file.not_found", "An archive is a folder, not a file or a link.", str(path)))
    return path


def _read_manifest(path: Path) -> dict:
    manifest = path / MANIFEST
    try:
        info = os.lstat(manifest)
    except FileNotFoundError:
        raise QueryFileError(_issue("file.not_found", "The archive has no manifest.json.", str(path))) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise _damaged("manifest.json is not a regular file.")
    if info.st_size > MAX_MANIFEST_BYTES:
        raise QueryFileError(_issue("query.too_large", f"manifest.json is larger than {MAX_MANIFEST_BYTES:,} bytes.", info.st_size))
    with open(manifest, "rb") as f:
        data = f.read(MAX_MANIFEST_BYTES + 1)
    if len(data) > MAX_MANIFEST_BYTES:
        raise QueryFileError(_issue("query.too_large", f"manifest.json is larger than {MAX_MANIFEST_BYTES:,} bytes."))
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
    unknown = sorted(set(document) - _KNOWN_TOP)
    if unknown:
        raise QueryFileError(tuple(_issue("file.unknown_field", f"Unknown field {k!r}.", k, (k,)) for k in unknown))
    missing = sorted(_KNOWN_TOP - set(document))
    if missing:
        raise QueryFileError(tuple(_issue("file.missing_field", f"Missing field {k!r}.", k, (k,)) for k in missing))
    return document


def _count(value: Any, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _malformed(f"{where} is a non-negative whole number.", (where,), value)
    return value


def archive_info(folder: Any) -> ArchiveInfo:
    """What an archive's manifest says, with its size measured on disk. Reads
    the manifest only; reports any leftover folders of an interrupted save."""
    path = _check_folder(folder)
    document = _read_manifest(path)
    query = Query.from_json(document["query"])
    size = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                size += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    complete = document["complete"]
    if not isinstance(complete, bool):
        raise _malformed("complete is true or false.", ("complete",), complete)
    return ArchiveInfo(
        path=str(path),
        schema=document["schema"],
        query=query,
        created_at=_parse_time(document["created_at"], "created_at"),
        n_rows=_count(document["n_rows"], "n_rows"),
        n_features=_count(document["n_features"], "n_features"),
        bytes_on_disk=size,
        complete=complete,
        leftovers=_leftovers(path),
    )


class MappedFiles:
    """The memory-mapped data files of one loaded archive, shared by every
    result that reads from them and closed when the last one closes."""

    def __init__(self) -> None:
        self._maps: dict = {}
        self._views: list = []
        self._count = 0
        self._lock = threading.Lock()
        self.closed = False

    def add(self, name: str, path: Path, size: int) -> memoryview:
        with open(path, "rb") as f:
            mapped = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        self._maps[name] = mapped
        if len(mapped) != size:
            raise _damaged("A data file's length does not match the manifest.", name)
        view = memoryview(mapped)
        self._views.append(view)
        return view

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
        for m in self._maps.values():
            m.close()
        self._maps.clear()


def _section(files: MappedFiles, base: memoryview, desc: Any, typecode_expected: bool, n: Optional[int], where: str) -> Any:
    if not isinstance(desc, dict):
        raise _malformed(f"{where} is an object.", (where,))
    offset = _count(desc.get("offset"), where + ".offset")
    if offset % 8:
        raise _damaged(f"{where} is not aligned.", offset)
    if typecode_expected:
        typecode = desc.get("type")
        if typecode not in _TYPECODES:
            raise _malformed(f"{where} names an unknown buffer type.", (where,), typecode)
        count = _count(desc.get("count"), where + ".count")
        if n is not None and count != n:
            raise _damaged(f"{where} has {count} entries, not {n}.", count)
        nbytes = count * _TYPECODES[typecode]
    else:
        typecode = None
        nbytes = _count(desc.get("length"), where + ".length")
    if offset < len(SIGNATURE) or offset + nbytes > base.nbytes:
        raise _damaged(f"{where} lies outside its data file.", offset)
    return files.view(base, offset, nbytes, typecode)


def _load_column(files: MappedFiles, base: memoryview, desc: Any, n: int, where: str) -> Any:
    if not isinstance(desc, dict):
        raise _malformed(f"{where} is an object.", (where,))
    kind = desc.get("kind")
    if kind == "dict":
        values = desc.get("values")
        if not isinstance(values, list) or not values or len(values) > 65_536 or not all(v is None or isinstance(v, str) for v in values):
            raise _malformed(f"{where}: a dictionary column's values are text or null.", (where,))
        codes = _section(files, base, desc.get("codes"), True, n, where + ".codes")
        if n and max(codes) >= len(values):
            raise _damaged(f"{where}: a code points past the column's values.")
        return DictColumn(tuple(values), codes)
    if kind == "int":
        data = _section(files, base, desc.get("data"), True, n, where + ".data")
        if data.format not in ("i", "q") and not isinstance(data, array):
            raise _damaged(f"{where}: an integer column holds 32- or 64-bit integers.")
        null = -(1 << 31) if data.itemsize == 4 else -(1 << 63)
        return IntColumn(data, null)
    if kind == "text":
        ends = _section(files, base, desc.get("ends"), True, n, where + ".ends")
        blob = _section(files, base, desc.get("blob"), False, None, where + ".blob")
        null_bit = (1 << 63) if desc.get("wide") else (1 << 31)
        if ends.itemsize * 8 < null_bit.bit_length():
            raise _damaged(f"{where}: the offsets are too narrow.")
        if n and (ends[n - 1] & (null_bit - 1)) > blob.nbytes:
            raise _damaged(f"{where}: the text offsets run past the text.")
        return TextColumn(ends, blob, null_bit)
    raise _malformed(f"{where} names an unknown column layout.", (where,), kind)


def _load_segment(files: MappedFiles, base: memoryview, desc: Any, width: int, where: str) -> Segment:
    if not isinstance(desc, dict):
        raise _malformed(f"{where} is an object.", (where,))
    n = _count(desc.get("n_rows"), where + ".n_rows")
    cols = desc.get("columns")
    if not isinstance(cols, list) or len(cols) != width:
        raise _damaged(f"{where} has {len(cols) if isinstance(cols, list) else 'no'} columns, not {width}.")
    partition, work = desc.get("partition"), desc.get("work")
    if not isinstance(partition, str) or not isinstance(work, str):
        raise _malformed(f"{where} names its partition and work.", (where,))
    columns = tuple(_load_column(files, base, c, n, f"{where}.columns[{j}]") for j, c in enumerate(cols))
    return Segment(columns, n, partition, work, holder=files)


def _load_features(path: Path) -> dict:
    features = {}
    with open(path, "rb") as f:
        for k, line in enumerate(f):
            if len(line) > MAX_GEOMETRY_LINE:
                raise QueryFileError(_issue("query.too_large", "A feature is larger than the archive allows."))
            try:
                obj = json.loads(line)
                feature = Feature(geoid=obj["geoid"], geojson=obj["geojson"], bounds=tuple(obj["bounds"]))
            except (ValueError, KeyError, TypeError):
                raise _damaged(f"Feature {k + 1} of {path.name} cannot be read.") from None
            features[feature.geoid] = feature
    return features


def _verify(path: Path, size: int, digest: str, name: str) -> None:
    if os.lstat(path).st_size != size:
        raise _damaged("A data file's length does not match the manifest.", name)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    if h.hexdigest() != digest:
        raise _damaged("A data file's checksum does not match the manifest.", name)


def load_result(folder: Any) -> StoredResult:
    """Read a saved result back, treating the folder as untrusted (see the
    module docstring). The result holds its files open until ``close()``."""
    path = _check_folder(folder)
    document = _read_manifest(path)
    query = Query.from_json(document["query"])
    coverage = Coverage.from_json(document["coverage"])
    _parse_time(document["created_at"], "created_at")
    if not isinstance(document["complete"], bool):
        raise _malformed("complete is true or false.", ("complete",), document["complete"])

    inventory = document["files"]
    if not isinstance(inventory, list):
        raise _malformed("files is a list.", ("files",))
    if len(inventory) > MAX_FILES:
        raise QueryFileError(_issue("query.too_large", f"An archive has at most {MAX_FILES:,} data files.", len(inventory)))
    known: dict = {}
    for entry in inventory:
        if not isinstance(entry, dict) or set(entry) != {"path", "bytes", "sha256"}:
            raise _malformed("A file entry names its path, bytes and sha256.", ("files",))
        name = entry["path"]
        file_path = _safe_file(path, name)
        size = _count(entry["bytes"], "files.bytes")
        digest = entry["sha256"]
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise _malformed("A file's sha256 is 64 hexadecimal digits.", ("files",), digest)
        if name in known:
            raise _malformed("A data file is listed twice.", ("files",), name)
        _verify(file_path, size, digest, name)
        known[name] = (file_path, size)

    sets_doc = document["sets"]
    if not isinstance(sets_doc, list) or len(sets_doc) != len(query.targets):
        raise _damaged("The archive has one set per target of its query.")
    leaves = {pc.id for pc in coverage.partitions if pc.is_leaf}
    files = MappedFiles()
    sets = []
    try:
        for i, entry in enumerate(sets_doc):
            if not isinstance(entry, dict) or entry.get("target") != i:
                raise _malformed("Sets are listed in target order.", ("sets", i))
            cols = entry.get("columns")
            columns = None if cols is None else tuple(Column.from_json(c) for c in cols)
            if columns is not None and [c.index for c in columns] != list(range(len(columns))):
                raise _damaged("A set's columns are numbered in order.")
            state = entry.get("state")
            if state not in ("data", "empty", "partial", "unresolved"):
                raise _malformed("A set's state is data, empty, partial or unresolved.", ("sets", i, "state"), state)
            segments, fragments = [], []
            data_file = entry.get("file")
            seg_docs = entry.get("segments") or []
            frag_docs = entry.get("fragments") or []
            if seg_docs or frag_docs:
                if data_file not in known or not str(data_file).startswith("sets/"):
                    raise _damaged("A set's data file is not in the inventory.", data_file)
                file_path, size = known[data_file]
                base = files.add(data_file, file_path, size)
                if bytes(base[: len(SIGNATURE)]) != SIGNATURE:
                    raise _damaged("A data file does not begin with the archive signature.", data_file)
                width = len(columns or ())
                for k, sd in enumerate(seg_docs):
                    seg = _load_segment(files, base, sd, width, f"sets[{i}].segments[{k}]")
                    if seg.partition not in leaves:
                        raise _damaged("A segment belongs to a partition that is not a leaf of the ledger.", seg.partition)
                    segments.append(seg)
                for k, fd in enumerate(frag_docs):
                    if not isinstance(fd, dict):
                        raise _malformed("A fragment is an object.", ("sets", i, "fragments", k))
                    fcols = tuple(Column.from_json(c) for c in fd.get("columns") or [])
                    seg = _load_segment(files, base, fd.get("segment"), len(fcols), f"sets[{i}].fragments[{k}]")
                    fid = fd.get("id")
                    if not isinstance(fid, str) or FRAGMENT_ID_RE.fullmatch(fid) is None or not isinstance(fd.get("work"), str):
                        raise _malformed("A fragment names its id and its work.", ("sets", i, "fragments", k), fid)
                    fragments.append(StoredFragment(fd["work"], fd.get("partition"), fcols, seg, id=fid))
            if sum(s.n_rows for s in segments) != _count(entry.get("n_rows"), "n_rows"):
                raise _damaged("A set's row count does not match its segments.")
            features = None
            geo = entry.get("geometry")
            if geo is not None:
                gfile = geo.get("file") if isinstance(geo, dict) else None
                if gfile not in known or not str(gfile).startswith("geometry/"):
                    raise _damaged("A set's geometry file is not in the inventory.", gfile)
                features = _load_features(known[gfile][0])
            sets.append(
                StoredSet(
                    target=query.targets[i],
                    columns=columns,
                    segments=segments,
                    fragments=tuple(fragments),
                    state=state,
                    features=features,
                )
            )
        failures = tuple(FailureRecord.from_json(f) for f in document["failures"] or [])
        notices = tuple(Issue.from_json(n) for n in document["notices"] or [])
        result = StoredResult(
            run_id=_text(document["run_id"], "run_id"),
            parent_run_id=document["parent_run_id"] if isinstance(document["parent_run_id"], str) else None,
            query=query,
            plan_digest=document["plan_digest"] if isinstance(document["plan_digest"], str) else None,
            catalog_generation=_count(document["catalog_generation"], "catalog_generation"),
            started_at=_parse_time(document["started_at"], "started_at"),
            finished_at=_parse_time(document["finished_at"], "finished_at"),
            sets=tuple(sets),
            coverage=coverage,
            failures=failures,
            notices=notices,
            policy_version=_count(document["policy_version"], "policy_version"),
            capability_version=_count(document["capability_version"], "capability_version"),
            holders=(files,),
        )
        problems = rows_problems(result)
        if problems:
            result.close()
            raise _damaged(f"The archive's rows disagree with its ledger: {problems[0][1]}.")
    except BaseException:
        files.close()
        raise
    if files._count == 0:  # nothing was mapped, or no result holds it
        files.close()
    return result


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise _malformed(f"{where} is text.", (where,), value)
    return value
