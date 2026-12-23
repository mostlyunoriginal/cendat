"""Loading an archive from an untrusted folder, and replacing one: files
opened once and read through the handle they were checked on, limits
before memory, every encoding validated, usable geometry, one error class,
the overwrite rule and what archive_info reports."""

import hashlib
import json
import os
import random
import shutil
import stat
import sys
from array import array

import pytest

from cendat.contracts import ALL, Attempt, Column, Expectation, Partition, QueryFileError, Resolution, Work, WorkRecord, intents_for
from cendat.contracts.query import MAX_TARGETS
from cendat.contracts.result import MAX_GEOJSON_CHARS
from cendat.engine import archive_info, ledger, load_result
from cendat.engine.store import Segment, StoredResult, StoredSet
from cendat.engine import archive as A
from cendat.engine.store import DICT_MAX
from cendat.testing import Fatal, MissingFeatures, ReferenceEngine, Scenario, county_case, wide_case
from cendat.engine import planner as P

from .fixtures.archives.editing import Edit

STATES = {"10": ["001", "003", "005"], "44": ["001", "003", "005", "007", "009"]}


@pytest.fixture
def engine(key):
    case = county_case(STATES, geometry=True, codes={"10": ["001", "003", "999"], "44": ["001", "003", "005", "007", "009"]})
    case.on("data", Fatal(), where={"state": "44"})
    case.on("geometry", MissingFeatures(("0500000US10003",)), where={"state": "10"})
    wide = wide_case(60, {"10": ["001", "003"], "44": ["001"]})
    wide.on("data", Fatal(), where={"state": "44"}, chunk=2)
    e = ReferenceEngine(Scenario(case, wide), key)
    e.cases = (case, wide)
    yield e
    e.close()


@pytest.fixture
def saved(engine, tmp_path):
    result = engine.start(engine.cases[0].query).result(timeout=10)
    result.save(tmp_path / "a")
    return tmp_path / "a"


def manifest_of(folder):
    return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))


def write_manifest(folder, manifest):
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def rewrite(folder, change):
    manifest = manifest_of(folder)
    change(manifest)
    write_manifest(folder, manifest)


def rehash(folder, manifest=None):
    """Make the inventory agree with the files as they are now, so that only
    the deeper checks can tell what changed."""
    manifest = manifest or manifest_of(folder)
    for entry in manifest["files"]:
        data = (folder / entry["path"]).read_bytes()
        entry.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    write_manifest(folder, manifest)


def codes_of(folder, **kw):
    with pytest.raises(QueryFileError) as info:
        load_result(folder, **kw)
    return info.value.codes


def synthetic(tmp_path, name="s", texts=None):
    """An archive of 300 rows whose columns are, in order, an integer
    column, a text column with non-ASCII text and nulls, and a dictionary
    column per geography."""
    case = county_case({"10": ["001", "003", "005"]}, variables=("B01001_001E",), geoids=False, name="text")
    texts = texts or [None if i % 50 == 7 else f"Cañón {i} – “x”" for i in range(300)]
    big = [str(10**6 + i * 7) for i in range(300)]
    seg = Segment.from_rows(list(zip(big, texts, ["10"] * 300, [("001", "003", "005")[i % 3] for i in range(300)])), range(4),
                            partition="p000001", work="w000001")
    assert [c.kind for c in seg.columns] == ["int", "text", "dict", "dict"]
    cols = (Column(index=0, name="B01001_001E", declared_type="int", effective_type="int"), Column(index=1, name="NAME", role="name"),
            Column(index=2, name="state", role="geography"), Column(index=3, name="county", role="geography"))
    q = case.query
    leaf = Partition(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL)
    request = P.data_request(q.targets[0], leaf.path, ALL, ("B01001_001E", "NAME"))
    record = WorkRecord(work=Work(id="w000001", kind="data", partitions=("p000001",), request=request,
                                  expects=Expectation(columns=tuple(c.name for c in cols), path=leaf.path, codes=ALL)),
                        state="answered", attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="ok", rows=300),), rows=300)
    coverage = ledger.build_coverage(intents_for(q), [leaf], [record], rows={"p000001": 300})
    from datetime import datetime, timezone

    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    # Its 300 rows repeat three places, as microdata rows may.
    resolution = Resolution(wildcards=(("state",),), unique_rows=(False,), geometry=(True,))
    result = StoredResult(run_id="r-00000000000000ab", parent_run_id=None, query=q, plan_digest="sha256:" + "0" * 64,
                          catalog_generation=1, started_at=now, finished_at=now,
                          sets=(StoredSet(target=q.targets[0], columns=cols, segments=[seg]),), coverage=coverage,
                          resolution=resolution)
    result.save(tmp_path / name)
    return tmp_path / name, result


def column_desc(folder, j):
    return Edit(folder).layout(0)["segments"][0]["columns"][j]


def relayout(folder, change):
    """Change the data file's layout (its length and checksum made to agree
    in the inventory)."""
    with Edit(folder) as e:
        change(e.layout(0))


def patch_buffer(folder, desc, values=None, raw=None, at=0):
    """Overwrite a typed buffer's entries (``values``) or raw bytes at an
    offset within a buffer, then make the inventory agree."""
    path = folder / "sets" / "0000.bin"
    data = bytearray(path.read_bytes())
    if values is not None:
        packed = array(desc["type"], values).tobytes()
        start = desc["offset"] + at * array(desc["type"]).itemsize
    else:
        packed, start = raw, desc["offset"] + at
    data[start:start + len(packed)] = packed
    path.write_bytes(bytes(data))
    rehash(folder)


# --------------------------------------------------------------------------
# One open per file; the bytes checked are the bytes read
# --------------------------------------------------------------------------


def test_each_file_is_opened_once_and_checked_through_that_handle(saved, monkeypatch):
    opened = []
    real = A._Folder.open

    def counting(self, relative):
        opened.append(relative)
        return real(self, relative)

    monkeypatch.setattr(A._Folder, "open", counting)
    with load_result(saved) as loaded:
        assert loaded[0].n_rows
    assert sorted(opened) == ["geometry/0000.jsonl", "ledger.jsonl", "manifest.json", "sets/0000.bin"]


def test_a_loaded_result_reads_the_bytes_that_were_checked(saved):
    loaded = load_result(saved)
    try:
        before = loaded[0].page(0, loaded[0].n_rows).rows
        path = saved / "sets" / "0000.bin"
        size = path.stat().st_size
        path.write_bytes(b"\xff" * size)  # changed on disk after loading
        assert loaded[0].page(0, loaded[0].n_rows).rows == before
    finally:
        loaded.close()


@pytest.mark.parametrize("grow", [True, False])
def test_a_file_that_changes_length_after_it_was_measured_is_damage(saved, monkeypatch, grow):
    real = A._Folder.open

    def stale_size(self, relative):
        fd, info = real(self, relative)
        if relative.startswith("sets/"):
            path = saved / relative
            if grow:
                with open(path, "ab") as f:  # it grows after fstat
                    f.write(b"\x00")
            else:
                os.truncate(path, info.st_size - 1)  # it shrinks after fstat
        return fd, info

    monkeypatch.setattr(A._Folder, "open", stale_size)
    assert codes_of(saved) == ("file.damaged",)


def test_where_folder_handles_are_not_available_each_part_is_checked(saved, tmp_path, monkeypatch):
    monkeypatch.setattr(A, "_DIR_FD", False)
    with load_result(saved) as loaded:
        assert loaded[0].n_rows
    os.remove(saved / "geometry" / "0000.jsonl")
    (saved / "geometry" / "0000.jsonl").mkdir()
    assert codes_of(saved) == ("file.damaged",)
    os.rmdir(saved / "geometry" / "0000.jsonl")
    assert codes_of(saved) == ("file.not_found",)
    try:
        os.symlink(saved / "sets" / "0000.bin", saved / "geometry" / "0000.jsonl")
    except (OSError, NotImplementedError):
        return
    assert codes_of(saved) == ("file.damaged",)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are a POSIX feature")
def test_a_named_pipe_in_place_of_a_data_file_is_refused_without_blocking(saved):
    os.remove(saved / "sets" / "0000.bin")
    os.mkfifo(saved / "sets" / "0000.bin")
    assert codes_of(saved) == ("file.damaged",)


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs POSIX permissions")
def test_an_unreadable_file_is_damage_not_an_os_error(saved):
    path = saved / "sets" / "0000.bin"
    os.chmod(path, 0)
    try:
        assert codes_of(saved) == ("file.damaged",)
    finally:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


# --------------------------------------------------------------------------
# Limits, before memory is committed
# --------------------------------------------------------------------------


def test_the_limits_agree_with_what_the_writer_and_the_contracts_allow():
    assert A.MAX_FILES == 2 * MAX_TARGETS
    assert A.MAX_GEOMETRY_LINE >= 6 * MAX_GEOJSON_CHARS + 4096
    assert A.MAX_DICT_VALUES == DICT_MAX
    assert A.MAX_DATA_BYTES <= 2**63 and A.MAX_ROWS < 2**31 and A.MAX_FEATURES <= A.MAX_ROWS


@pytest.mark.parametrize(
    "change",
    [
        lambda m: [f.update(bytes=A.MAX_DATA_BYTES + 1) for f in m["files"] if f["path"].startswith("sets/")],
        lambda m: [f.update(bytes=A.MAX_GEOMETRY_BYTES + 1) for f in m["files"] if f["path"].startswith("geometry/")],
        lambda m: m.update(files=[{"path": f"sets/{i:04d}.bin", "bytes": 0, "sha256": "0" * 64} for i in range(A.MAX_FILES + 1)]),
        lambda m: m["sets"][0].update(n_rows=A.MAX_ROWS + 1),
        lambda m: m["sets"][0].update(fragments=1, fragment_rows=A.MAX_ROWS + 1),
        lambda m: [f.update(bytes=A.MAX_LEDGER_BYTES + 1) for f in m["files"] if f["path"] == "ledger.jsonl"],
        lambda m: m["sets"][0]["geometry"].update(features=A.MAX_FEATURES + 1),
    ],
    ids=["data bytes", "geometry bytes", "file count", "rows", "fragment rows", "ledger bytes", "features"],
)
def test_declared_sizes_past_a_limit_are_refused_before_any_data_file_is_opened(saved, monkeypatch, change):
    rewrite(saved, change)
    opened = []
    real = A._Folder.open

    def counting(self, relative):
        opened.append(relative)
        return real(self, relative)

    monkeypatch.setattr(A._Folder, "open", counting)
    assert codes_of(saved) == ("query.too_large",)
    assert opened == ["manifest.json"]


def test_an_oversized_manifest_is_refused_before_it_is_read(saved, monkeypatch):
    monkeypatch.setattr(A, "MAX_MANIFEST_BYTES", 64)
    assert codes_of(saved) == ("query.too_large",)


def test_a_geometry_line_is_bounded_while_it_is_read(saved, monkeypatch):
    monkeypatch.setattr(A, "MAX_GEOMETRY_LINE", 16)
    seen = []
    real = A.load_document

    def spy(data, **kw):
        if kw.get("what") == "feature":
            seen.append(len(data))
        return real(data, **kw)

    monkeypatch.setattr(A, "load_document", spy)
    assert codes_of(saved) == ("query.too_large",)
    assert all(n <= 16 for n in seen)  # no feature line was parsed whole


@pytest.mark.parametrize(
    "limit, value",
    [("MAX_ROWS", 1), ("MAX_FEATURES", 0), ("MAX_GEOMETRY_LINE", 32), ("MAX_DATA_BYTES", 8), ("MAX_MANIFEST_BYTES", 2048),
     ("MAX_GEOMETRY_BYTES", 64), ("MAX_FILES", 1)],
)
def test_the_writer_refuses_what_its_loader_would_refuse(engine, tmp_path, monkeypatch, limit, value):
    result = engine.start(engine.cases[0].query).result(timeout=10)
    monkeypatch.setattr(A, limit, value)
    with pytest.raises(QueryFileError) as info:
        result.save(tmp_path / "big")
    assert info.value.codes == ("query.too_large",)
    assert os.listdir(tmp_path) == []


# --------------------------------------------------------------------------
# Every encoding validated before a set is offered
# --------------------------------------------------------------------------


def test_a_synthetic_archive_with_text_loads(tmp_path):
    folder, result = synthetic(tmp_path)
    for mapped in (False, True):
        with load_result(folder, map_files=mapped) as loaded:
            assert loaded[0].page(0, 300).rows == result[0].page(0, 300).rows


@pytest.mark.parametrize(
    "damage",
    [
        # dictionary codes
        lambda f: patch_buffer(f, column_desc(f, 2)["codes"], values=[200]),
        lambda f: relayout(f, lambda L: L["segments"][0]["columns"][2]["codes"].update(type="b")),
        lambda f: relayout(f, lambda L: L["segments"][0]["columns"][2].update(values=["10", "10"])),
        # integers of the declared width
        lambda f: relayout(f, lambda L: L["segments"][0]["columns"][0]["data"].update(type="I")),
        lambda f: relayout(f, lambda L: L["segments"][0]["columns"][0]["data"].update(type="q")),
        # text offsets
        lambda f: patch_buffer(f, column_desc(f, 1)["ends"], values=[5], at=10),
        lambda f: patch_buffer(f, column_desc(f, 1)["ends"], values=[column_desc(f, 1)["blob"]["length"] + 8], at=299),
        lambda f: patch_buffer(f, column_desc(f, 1)["blob"], raw=b"\xff", at=3),
        lambda f: relayout(f, lambda L: L["segments"][0]["columns"][1]["blob"].update(
            length=L["segments"][0]["columns"][1]["blob"]["length"] - 1)),
        lambda f: relayout(f, lambda L: L["segments"][0]["columns"][1]["blob"].update(
            length=L["segments"][0]["columns"][1]["blob"]["length"] + 1)),
        lambda f: relayout(f, lambda L: L["segments"][0]["columns"][1].update(wide=1)),
        # null markers: a null cell that takes bytes
        lambda f: patch_buffer(f, column_desc(f, 1)["ends"], values=[(1 << 31) | 1], at=0),
    ],
    ids=["code past values", "signed codes", "repeated values", "unsigned ints", "wrong int width", "offsets backwards",
         "offset past text", "invalid utf-8", "text cut short", "text after last cell", "wide not a bool",
         "null with bytes"],
)
def test_every_encoding_is_validated_completely(tmp_path, damage):
    folder, _ = synthetic(tmp_path)
    damage(folder)
    codes = codes_of(folder)
    assert len(codes) == 1 and codes[0] in ("file.damaged", "file.malformed")


def test_an_offset_inside_a_character_is_found(tmp_path):
    folder, _ = synthetic(tmp_path, texts=[f"é{i}" for i in range(300)])
    # The first cell starts with a two-byte character: an end at 1 splits it.
    patch_buffer(folder, column_desc(folder, 1)["ends"], values=[1], at=0)
    assert codes_of(folder) == ("file.damaged",)


def test_buffers_must_lie_where_the_writer_put_them(tmp_path):
    folder, _ = synthetic(tmp_path)
    data = column_desc(folder, 0)["data"]
    ends = column_desc(folder, 1)["ends"]
    for change in (
        lambda L: L["segments"][0]["columns"][1]["ends"].update(offset=data["offset"]),  # overlaps
        lambda L: L["segments"][0]["columns"][1]["ends"].update(offset=ends["offset"] + 8),  # a gap
    ):
        original = manifest_of(folder), (folder / "sets" / "0000.bin").read_bytes()
        relayout(folder, change)
        assert codes_of(folder) == ("file.damaged",)
        write_manifest(folder, original[0])
        (folder / "sets" / "0000.bin").write_bytes(original[1])
    with Edit(folder) as e:
        e.data(0).extend(b"\x00" * 8)  # bytes after the last buffer, before the layout
    assert codes_of(folder) == ("file.damaged",)


def test_declared_counts_must_be_backed_by_buffers(tmp_path):
    folder, _ = synthetic(tmp_path)

    with Edit(folder) as e:
        e.manifest["sets"][0]["columns"] = []
        e.layout(0)["segments"][0]["columns"] = []
    assert codes_of(folder) == ("file.damaged",)


def test_a_fragment_without_columns_cannot_declare_rows(engine, tmp_path):
    result = engine.start(engine.cases[1].query).result(timeout=10)
    result.save(tmp_path / "w")

    with Edit(tmp_path / "w") as e:
        frag = e.layout(0)["fragments"][0]
        frag["columns"] = []
        frag["segment"]["columns"] = []
        frag["segment"]["n_rows"] = 10**6
        e.manifest["sets"][0]["fragment_rows"] = 10**6
    assert codes_of(tmp_path / "w") == ("file.damaged",)


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------


def _set_geometry(folder, lines, features):
    path = folder / "geometry" / "0000.jsonl"
    path.write_bytes(b"".join(lines))
    manifest = manifest_of(folder)
    manifest["n_features"] += features - manifest["sets"][0]["geometry"]["features"]
    manifest["sets"][0]["geometry"]["features"] = features
    rehash(folder, manifest)


def _lines(folder):
    return (folder / "geometry" / "0000.jsonl").read_bytes().splitlines(keepends=True)


def _with_geojson(line, geojson):
    obj = json.loads(line)
    obj["geojson"] = geojson
    return json.dumps(obj).encode() + b"\n"


@pytest.mark.parametrize(
    "geojson",
    ["null", "[]", '{"type": "Polygon"}', '{"type": "Circle", "coordinates": [0, 0]}', '{"type": "Point", "coordinates": []}',
     '{"type": "Point", "coordinates": [1]}', '{"type": "Polygon", "coordinates": [[1, 2]]}', '{"type": "Point", "coordinates": [1, NaN]}',
     '{"type": "Point", "coordinates": [true, 1]}', '{"type": "GeometryCollection", "geometries": []}', "not json"],
)
def test_a_feature_must_be_a_usable_geometry(saved, geojson):
    lines = _lines(saved)
    _set_geometry(saved, [_with_geojson(lines[0], geojson)] + lines[1:], len(lines))
    assert codes_of(saved) == ("file.damaged",)


def test_bounds_must_be_a_list_of_four_numbers(saved):
    lines = _lines(saved)
    for bounds in ("x", [1, 2, 3], [0, 0, "1", 1], [2, 0, 1, 1]):
        obj = json.loads(lines[0])
        obj["bounds"] = bounds
        _set_geometry(saved, [json.dumps(obj).encode() + b"\n"] + lines[1:], len(lines))
        assert codes_of(saved) == ("file.damaged",)


def test_repeated_feature_identifiers_are_refused(saved):
    lines = _lines(saved)
    _set_geometry(saved, lines + lines[:1], len(lines) + 1)
    assert codes_of(saved) == ("file.damaged",)


def test_the_feature_count_must_match_the_manifest(saved):
    lines = _lines(saved)
    _set_geometry(saved, lines[:-1], len(lines))
    assert codes_of(saved) == ("file.damaged",)
    _set_geometry(saved, lines, len(lines) - 1)
    assert codes_of(saved) == ("file.damaged",)
    _set_geometry(saved, lines[:-1] + [lines[-1].rstrip(b"\n")], len(lines))
    assert codes_of(saved) == ("file.damaged",)


# --------------------------------------------------------------------------
# Mapping or reading
# --------------------------------------------------------------------------


def test_mapping_is_a_choice_and_reads_the_same(saved):
    with load_result(saved) as held, load_result(saved, map_files=True) as mapped:
        for x, y in zip(held.sets, mapped.sets):
            if x.columns is not None:
                assert x.page(0, x.n_rows).rows == y.page(0, y.n_rows).rows
        assert mapped.holders[0] is not held.holders[0]
    assert "map_files" in A.load_result.__doc__ and "truncat" in A.load_result.__doc__


# --------------------------------------------------------------------------
# One error class
# --------------------------------------------------------------------------


def _paths(value, prefix=()):
    if isinstance(value, dict):
        for k, v in value.items():
            yield prefix + (k,)
            yield from _paths(v, prefix + (k,))
    elif isinstance(value, list):
        for i, v in enumerate(value[:3]):
            yield prefix + (i,)
            yield from _paths(v, prefix + (i,))


def _put(doc, path, value):
    for p in path[:-1]:
        doc = doc[p]
    doc[path[-1]] = value


def test_no_malformed_value_escapes_as_a_plain_exception(saved):
    original = manifest_of(saved)
    rng = random.Random(20261219)
    paths = [p for p in _paths(original) if p[0] != "coverage" or rng.random() < 0.1]
    weird = [None, "x", -1, 10**30, 1.5, True, [], {}, [None], {"kind": "dict"}, "\ud800"]
    for path in rng.sample(paths, min(160, len(paths))):
        doc = json.loads(json.dumps(original))
        _put(doc, path, rng.choice(weird))
        write_manifest(saved, doc)
        try:
            load_result(saved).close()
        except QueryFileError as exc:
            assert exc.codes and set(exc.codes) <= A.ARCHIVE_CODES
    write_manifest(saved, original)


@pytest.mark.parametrize("text", [b"", b"\xff\xfe", b"[]", b'{"schema": 1', b'{"schema": 1, "kind": "cendat-result", "x": "\\ud800"}'])
def test_a_manifest_that_is_not_an_archive_document_is_refused(saved, text):
    (saved / "manifest.json").write_bytes(text)
    assert codes_of(saved)[0] in ("file.malformed", "file.missing_field", "file.unknown_field")


def test_identifiers_follow_their_grammar(saved):
    for change in (lambda e: e.manifest.update(run_id="run-1"), lambda e: e.manifest.update(parent_run_id=5),
                   lambda e: e.manifest.update(plan_digest="md5:00"), lambda e: e.layout(0)["works"].__setitem__(0, "job 1")):
        original = manifest_of(saved), (saved / "sets" / "0000.bin").read_bytes()
        with Edit(saved) as e:
            change(e)
        assert codes_of(saved) == ("file.malformed",)
        write_manifest(saved, original[0])
        (saved / "sets" / "0000.bin").write_bytes(original[1])


def test_counts_must_agree_with_the_sets(saved):
    for change in (lambda m: m.update(n_rows=m["n_rows"] + 1), lambda m: m.update(n_features=m["n_features"] + 1),
                   lambda m: m.update(complete=not m["complete"]), lambda m: m["sets"][0].update(file=None),
                   lambda m: m["sets"][0].update(segments=0, ranges=0, fragments=0, fragment_rows=0, n_rows=0),
                   lambda m: m["sets"][0].update(columns=None),
                   lambda m: m["sets"][0]["columns"][1].update(name=m["sets"][0]["columns"][0]["name"],
                                                               occurrence=m["sets"][0]["columns"][0]["occurrence"])):
        original = manifest_of(saved)
        rewrite(saved, change)
        assert codes_of(saved) == ("file.damaged",)
        write_manifest(saved, original)


def test_an_unused_inventory_entry_is_damage(saved):
    shutil.copy(saved / "sets" / "0000.bin", saved / "sets" / "0007.bin")
    manifest = manifest_of(saved)
    manifest["files"].append(dict(manifest["files"][0], path="sets/0007.bin"))
    write_manifest(saved, manifest)
    assert codes_of(saved) == ("file.damaged",)


def test_an_existing_folder_without_overwrite_is_the_archive_error(saved, engine):
    result = engine.start(engine.cases[0].query).result(timeout=10)
    with pytest.raises(QueryFileError) as info:
        result.save(saved)
    assert info.value.codes == ("file.exists",)


# --------------------------------------------------------------------------
# Overwrite replaces only an archive
# --------------------------------------------------------------------------


def _tree(folder):
    return sorted((p.relative_to(folder).as_posix(), p.read_bytes() if p.is_file() else None) for p in folder.rglob("*"))


@pytest.mark.parametrize(
    "prepare",
    [
        lambda f: (f / "notes.txt").write_text("mine", encoding="utf-8"),
        lambda f: (f / "sets" / "extra").mkdir(),
        lambda f: (f / "sets" / "0000.txt").write_text("x", encoding="utf-8"),
        lambda f: (f / "manifest.json").write_text('{"schema": 1, "kind": "photos"}', encoding="utf-8"),
        lambda f: (f / "manifest.json").write_text('{"schema": "1", "kind": "cendat-result"}', encoding="utf-8"),
        lambda f: (f / "manifest.json").write_text("not json", encoding="utf-8"),
        lambda f: os.remove(f / "manifest.json"),
    ],
    ids=["a file of its own", "a folder inside", "an unknown data file", "another kind", "bad schema", "no json", "no manifest"],
)
def test_overwrite_refuses_a_folder_that_is_not_only_an_archive(saved, engine, prepare):
    prepare(saved)
    before = _tree(saved)
    result = engine.start(engine.cases[1].query).result(timeout=10)
    with pytest.raises(QueryFileError) as info:
        result.save(saved, overwrite=True)
    assert info.value.codes == ("file.exists",)
    assert _tree(saved) == before
    assert sorted(os.listdir(saved.parent)) == ["a"]


def test_overwrite_refuses_an_ordinary_folder_and_a_link(engine, tmp_path):
    mine = tmp_path / "mine"
    (mine / "deep").mkdir(parents=True)
    (mine / "deep" / "photo.jpg").write_bytes(b"\xff\xd8")
    result = engine.start(engine.cases[0].query).result(timeout=10)
    for target in (mine, tmp_path / "empty"):
        target.mkdir(exist_ok=True)
        with pytest.raises(QueryFileError):
            result.save(target, overwrite=True)
    assert (mine / "deep" / "photo.jpg").read_bytes() == b"\xff\xd8"
    try:
        os.symlink(mine, tmp_path / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        return
    with pytest.raises(QueryFileError):
        result.save(tmp_path / "link", overwrite=True)
    assert (mine / "deep" / "photo.jpg").exists()


def test_overwrite_replaces_an_archive_of_this_kind(saved, engine):
    assert A.is_archive_folder(saved)
    result = engine.start(engine.cases[1].query).result(timeout=10)
    result.save(saved, overwrite=True)
    assert archive_info(saved).query == result.query
    assert sorted(os.listdir(saved.parent)) == ["a"]


def test_overwrite_refuses_an_archive_it_cannot_read_in_full(saved, engine):
    """Only a folder whose manifest this version reads in full, and whose
    inventory is exactly the files present, is removed: a newer archive
    (or a damaged manifest) is refused and left in place."""
    rewrite(saved, lambda m: m.update(schema=7))
    assert not A.is_archive_folder(saved)
    before = sorted(p.relative_to(saved).as_posix() for p in saved.rglob("*"))
    result = engine.start(engine.cases[1].query).result(timeout=10)
    with pytest.raises(QueryFileError) as info:
        result.save(saved, overwrite=True)
    assert {i.code for i in info.value.issues} == {"file.exists"}
    assert sorted(p.relative_to(saved).as_posix() for p in saved.rglob("*")) == before


def test_removing_an_old_archive_deletes_only_its_own_files(saved):
    entries = A.is_archive_folder(saved, entries=True)
    assert "manifest.json" in entries and "sets/0000.bin" in entries
    (saved / "geometry" / "late.txt").write_text("appeared afterwards", encoding="utf-8")
    A._remove_archive(saved, entries)
    assert sorted(p.relative_to(saved).as_posix() for p in saved.rglob("*")) == ["geometry", "geometry/late.txt"]


# --------------------------------------------------------------------------
# archive_info reports what it verified
# --------------------------------------------------------------------------


def test_archive_info_measures_only_the_inventory(saved):
    info = archive_info(saved)
    assert info.inventory_matches and info.bytes_on_disk == info.declared_bytes
    assert not (info.missing_files or info.resized_files or info.unlisted_files)
    (saved / "big.iso").write_bytes(b"\x00" * 4096)
    (saved / "geometry" / "0009.jsonl").write_bytes(b"x")
    other = archive_info(saved)
    assert other.bytes_on_disk == info.bytes_on_disk
    assert other.unlisted_files == ("big.iso", "geometry/0009.jsonl") and not other.inventory_matches


def test_archive_info_checks_what_it_reports(saved):
    rewrite(saved, lambda m: m.update(complete="yes"))
    with pytest.raises(QueryFileError) as info:
        archive_info(saved)
    assert info.value.codes == ("file.malformed",)


def test_archive_info_reports_a_folder_where_a_file_belongs_as_missing(saved):
    os.remove(saved / "sets" / "0000.bin")
    (saved / "sets" / "0000.bin").mkdir()
    assert archive_info(saved).missing_files == ("sets/0000.bin",)


def test_archive_info_reports_missing_and_resized_files(saved):
    with open(saved / "geometry" / "0000.jsonl", "ab") as f:
        f.write(b"\n")
    os.remove(saved / "sets" / "0000.bin")
    info = archive_info(saved)
    assert info.missing_files == ("sets/0000.bin",) and info.resized_files == ("geometry/0000.jsonl",)
    assert not info.inventory_matches and info.bytes_on_disk < info.declared_bytes
    assert info.n_rows == manifest_of(saved)["n_rows"]  # as the manifest states it


def test_leftovers_are_found_when_the_archive_itself_is_missing(saved):
    os.rename(saved, saved.parent / ".a.old-0badf00d")
    with pytest.raises(QueryFileError) as info:
        archive_info(saved)
    assert set(info.value.codes) == {"file.not_found"}
    assert [i.value for i in info.value.issues[1:]] == [".a.old-0badf00d"]
    assert info.value.issues[1].path == ("leftovers", 0) and "interrupted save" in str(info.value)
    with pytest.raises(QueryFileError) as again:
        load_result(saved)
    assert len(again.value.issues) == 2
