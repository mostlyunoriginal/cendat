"""The saved layout: the index that places every row in one leaf, each data
file's layout and trailer, the ledger read record by record, and a writer
that saves only the rows its result holds."""

import hashlib
import json
import random
import shutil
import types
from array import array
from pathlib import Path

import pytest

from cendat.contracts import Column, Issue, QueryFileError, Target, Variables
from cendat.engine import archive as A
from cendat.engine import ledger as L
from cendat.engine import load_result
from cendat.engine.store import SegmentBuilder, StoredSet
from cendat.testing import ReferenceEngine, Rows, Scenario, county_case

from .fixtures.archives import make_golden_archives as G
from .fixtures.archives.editing import Edit, read_ledger
from .helpers import ACS5, COUNTY

GOLDEN = Path(G.__file__).resolve().parent


@pytest.fixture
def golden(tmp_path):
    """A copy of the complete golden archive: one segment of five rows, two
    ranges (three rows of state 10, then two of state 44)."""
    def copy(name="complete_geometry"):
        dst = tmp_path / name
        shutil.copytree(GOLDEN / name, dst, ignore=shutil.ignore_patterns("__pycache__"))
        return dst

    return copy


def codes_of(folder, **kw):
    with pytest.raises(QueryFileError) as info:
        load_result(folder, **kw)
    return info.value.codes


def ranges_of(e):
    r = e.layout(0)["ranges"]
    return array("I", bytes(e.data(0)[r["offset"]:r["offset"] + 4 * r["count"]]))


def set_ranges(e, flat):
    r = e.layout(0)["ranges"]
    assert len(flat) == r["count"]
    e.data(0)[r["offset"]:r["offset"] + 4 * r["count"]] = flat.tobytes()


def test_the_golden_archive_holds_one_segment_and_two_ranges(golden):
    with Edit(golden()) as e:
        assert len(e.layout(0)["segments"]) == 1 and e.layout(0)["partitions"] == ["p000001", "p000002"]
        assert list(ranges_of(e)) == [0, 0, 0, 0, 3, 1, 1, 0, 3, 2]
    with load_result(GOLDEN / "complete_geometry") as r:
        assert [(p.partition, p.work, p.first, p.n_rows) for p in r[0].pieces] == [
            ("p000001", "w000001", 0, 3), ("p000002", "w000002", 3, 2)]
        assert r[0].pieces[0].segment is r[0].pieces[1].segment


def _range(k, field, value):
    def change(flat):
        flat[5 * k + field] = value
    return change


@pytest.mark.parametrize(
    "change",
    [
        _range(1, 3, 0),  # the second range starts where the first does: shared rows, rows left out
        _range(1, 4, 3),  # past the end of its segment
        _range(1, 4, 0),  # no rows
        _range(1, 0, 9),  # a partition the index does not list
        _range(1, 1, 9),  # a reply the index does not list
        _range(1, 2, 1),  # a segment the file does not have
        _range(1, 0, 0),  # both ranges name one leaf: the other is listed and unused
    ],
    ids=["overlap", "outside", "empty", "partition", "reply", "segment", "unused entry"],
)
def test_every_row_belongs_to_exactly_one_leaf(golden, change):
    folder = golden()
    with Edit(folder) as e:
        flat = ranges_of(e)
        change(flat)
        set_ranges(e, flat)
    assert codes_of(folder) == ("file.damaged",)


def test_a_range_cut_short_leaves_rows_of_its_segment_out(golden):
    folder = golden()
    with Edit(folder) as e:
        flat = ranges_of(e)
        flat[4] = 2  # rows 0 to 2 of state 10, row 2 held by no leaf
        set_ranges(e, flat)
        e.manifest["sets"][0]["n_rows"] -= 1
        e.manifest["n_rows"] -= 1
    assert codes_of(folder) == ("file.damaged",)


@pytest.mark.parametrize(
    "change",
    [
        lambda L: L["partitions"].append("p000099"),
        lambda L: L["partitions"].__setitem__(1, "p000001"),
        lambda L: L["works"].__setitem__(1, "w000001"),
        lambda L: L["partitions"].__setitem__(0, "p000003"),  # a partition the ledger does not have
    ],
    ids=["unused", "partition twice", "reply twice", "not a leaf"],
)
def test_the_index_lists_each_leaf_and_reply_once(golden, change):
    folder = golden()
    with Edit(folder) as e:
        change(e.layout(0))
    assert codes_of(folder) == ("file.damaged",)


def test_a_partition_that_was_split_cannot_hold_rows(tmp_path, key):
    case = county_case({"10": ["001", "003", "005"]}, codes={"10": ["001", "003", "999"]})
    e = ReferenceEngine(Scenario(case), key)
    try:
        r = e.start(case.query).result(timeout=30)
        split = next(pc.id for pc in r.coverage.partitions if not pc.is_leaf)
        r.save(tmp_path / "a")
    finally:
        e.close()
    with Edit(tmp_path / "a") as edit:
        edit.layout(0)["partitions"][0] = split
    assert codes_of(tmp_path / "a") == ("file.damaged",)


# --------------------------------------------------------------------------
# The trailer and the layout
# --------------------------------------------------------------------------


def _raw(folder, change):
    path = folder / "sets" / "0000.bin"
    path.write_bytes(change(bytearray(path.read_bytes())))
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        data = (folder / entry["path"]).read_bytes()
        entry.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _trailer(change):
    def edit(data):
        offset, length = A.TRAILER.unpack(bytes(data[-16:]))
        offset, length = change(offset, length)
        return data[:-16] + A.TRAILER.pack(offset, length)
    return edit


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d + b"\x00" * 8,  # bytes after the trailer
        lambda d: d[:20],  # too short for a layout
        _trailer(lambda o, n: (o + 1, n)),  # not aligned
        _trailer(lambda o, n: (o + 8, n)),  # the layout does not end where the trailer begins
        _trailer(lambda o, n: (o, n + 64)),  # longer than the file
        _trailer(lambda o, n: (0, n)),  # over the signature
        _trailer(lambda o, n: (o, 2**63)),
        lambda d: d[:A.TRAILER.unpack(bytes(d[-16:]))[0]] + b"[]" + b"\x00" * ((-(A.TRAILER.unpack(bytes(d[-16:]))[0] + 2)) % 8)
        + A.TRAILER.pack(A.TRAILER.unpack(bytes(d[-16:]))[0], 2),  # a layout that is not an object
    ],
    ids=["after", "short", "unaligned", "gap", "past the end", "over the signature", "huge", "not an object"],
)
def test_the_trailer_and_the_layout_are_checked(golden, change):
    folder = golden()
    _raw(folder, change)
    codes = codes_of(folder)
    assert len(codes) == 1 and codes[0] in ("file.damaged", "file.malformed")


def test_a_layout_past_its_limit_is_refused(golden, monkeypatch):
    folder = golden()
    monkeypatch.setattr(A, "MAX_LAYOUT_BYTES", 64)
    assert codes_of(folder) == ("query.too_large",)


def test_an_edit_of_the_layout_without_its_checksum_is_damage(golden):
    """The dictionaries moved from the manifest into the data files, whose
    checksums the manifest holds: changing one is damage unless the
    inventory is changed too. (The archive as written when its small
    columns were dictionaries: the same format.)"""
    folder = golden("earlier_forms/complete_geometry")
    e = Edit(folder)
    values = next(c["values"] for c in e.layout(0)["segments"][0]["columns"] if c["kind"] == "dict"
                  and any("US" in (v or "") for v in c["values"]))
    values.reverse()
    e.save(rehash_files=False)
    assert codes_of(folder) == ("file.damaged",)
    e = Edit(folder)
    e.save()  # the inventory made to agree: the (self-consistent) edit loads, as the manifest's did
    with load_result(folder) as r:
        assert r.complete


# --------------------------------------------------------------------------
# The ledger
# --------------------------------------------------------------------------


def _lines(folder, change):
    path = folder / "ledger.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(change(lines)))
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        data = (folder / entry["path"]).read_bytes()
        entry.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _work_get(value):
    def change(lines):
        k = next(i for i, x in enumerate(lines) if x.startswith(b'{"work"'))
        record = json.loads(lines[k])
        record["work"]["work"]["request"]["get"] = value
        lines[k] = json.dumps(record).encode() + b"\n"
        return lines
    return change


@pytest.mark.parametrize(
    "change,code",
    [
        (lambda lines: lines[1:2] + lines[:1] + lines[2:], "file.malformed"),  # a partition before the intent
        (lambda lines: lines + [b'{"thing":1}\n'], "file.malformed"),
        (lambda lines: [b'{"intent":{},"partition":{}}\n'] + lines[1:], "file.malformed"),
        (lambda lines: [b'{"columns":[1,2]}\n'] + lines, "file.malformed"),
        (lambda lines: [b"[]\n"] + lines, "file.malformed"),
        (lambda lines: [b"not json\n"] + lines, "file.malformed"),
        (_work_get(99), "file.malformed"),  # a list of columns never written
        (_work_get(-1), "file.malformed"),
        (_work_get(True), "file.malformed"),
        (lambda lines: lines[:-1] + [lines[-1].rstrip(b"\n")], "file.damaged"),  # no end to its last line
        (lambda lines: lines + [b'{"intent":{"id":"i0002","target":0,"clauses":[0],"geometry":true}}\n'], "file.malformed"),
    ],
    ids=["order", "kind", "two fields", "columns", "array", "json", "missing list", "negative list", "list true",
         "last line", "intent last"],
)
def test_the_ledger_is_read_record_by_record_and_checked(golden, change, code):
    folder = golden()
    _lines(folder, change)
    assert code in codes_of(folder)


def test_the_ledger_counts_its_records_against_the_manifest(golden):
    folder = golden()
    with Edit(folder) as e:
        e.ledger["notices"].append(Issue(code="scope.code_recovered", message="m").to_json())
    # the counts were made to agree: the notice is read (and is not a failure)
    with load_result(folder) as r:
        assert len(r.notices) == 1
    e = Edit(folder)
    e.ledger["notices"].clear()
    e.save(counts=False)
    assert codes_of(folder) == ("file.damaged",)


def test_a_ledger_record_is_bounded_while_it_is_read(golden, monkeypatch):
    folder = golden()
    monkeypatch.setattr(A, "MAX_LEDGER_LINE", 100)
    seen = []
    real = A.load_document

    def spy(data, **kw):
        if kw.get("what") == "ledger record":
            seen.append(len(data))
        return real(data, **kw)

    monkeypatch.setattr(A, "load_document", spy)
    assert codes_of(folder) == ("query.too_large",)
    assert all(n <= 100 for n in seen)


def test_the_ledger_must_be_in_the_inventory_and_intact(golden):
    folder = golden()
    original = (folder / "manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(original)
    manifest["files"] = [f for f in manifest["files"] if f["path"] != "ledger.jsonl"]
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert codes_of(folder) == ("file.damaged",)
    (folder / "manifest.json").write_text(original, encoding="utf-8")
    data = bytearray((folder / "ledger.jsonl").read_bytes())
    data[10] ^= 1
    (folder / "ledger.jsonl").write_bytes(bytes(data))
    assert codes_of(folder) == ("file.damaged",)
    (folder / "ledger.jsonl").unlink()
    assert codes_of(folder) == ("file.not_found",)


def test_a_ledger_that_changes_length_after_it_was_measured_is_damage(golden, monkeypatch):
    folder = golden()
    real = A._Folder.open

    def growing(self, relative):
        fd, info = real(self, relative)
        if relative == "ledger.jsonl":
            with open(folder / relative, "ab") as f:
                f.write(b"\n")
        return fd, info

    monkeypatch.setattr(A._Folder, "open", growing)
    assert codes_of(folder) == ("file.damaged",)


def test_column_lists_are_written_once_and_shared_when_read(golden):
    folder = golden()
    lines = (folder / "ledger.jsonl").read_bytes().splitlines()
    kinds = [next(iter(json.loads(x))) for x in lines]
    lists = [x for x in lines if x.startswith(b'{"columns"')]
    assert len(lists) == len(set(lists)) < kinds.count("work") == 4  # two data requests, two boundary requests
    work = [json.loads(x)["work"] for x in lines if x.startswith(b'{"work"')]
    data = [w for w in work if w["work"]["request"]["endpoint"] == "data"]
    assert all(isinstance(w["work"]["request"]["get"], int) and isinstance(w["work"]["expects"]["columns"], int) for w in data)
    with load_result(folder) as r:
        records = [w for w in r.coverage.work if w.work.kind == "data"]
        assert records[0].work.request.get is records[1].work.request.get
        assert records[0].work.expects.columns is records[1].work.expects.columns
    assert read_ledger(folder / "ledger.jsonl")["work"][0]["work"]["request"]["get"] == list(records[0].work.request.get)


# --------------------------------------------------------------------------
# Damage of any kind is a typed error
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


WEIRD = [None, "x", -1, 10**30, 1.5, True, [], {}, [None], {"kind": "dict"}, "\ud800", 2**32]


@pytest.mark.parametrize("name", G.NAMES)
def test_no_malformed_layout_or_ledger_value_escapes_as_a_plain_exception(golden, name):
    folder = golden(name)
    original = {p: (folder / p).read_bytes() for p in ("manifest.json", "ledger.jsonl", "sets/0000.bin")}
    first = Edit(folder)
    targets = [("layout", p) for p in _paths(first.layout(0))] + [
        ("ledger", (kind,) + p) for kind in ("intents", "partitions", "work", "failures") for p in _paths(first.ledger[kind])]
    rng = random.Random(20261220)
    for where, path in rng.sample(targets, min(120, len(targets))):
        for p, data in original.items():
            (folder / p).write_bytes(data)
        e = Edit(folder)
        _put(e.layout(0) if where == "layout" else e.ledger, path, rng.choice(WEIRD))
        e.save()
        try:
            load_result(folder).close()
        except QueryFileError as exc:
            assert exc.codes and set(exc.codes) <= A.ARCHIVE_CODES, (where, path, exc.codes)


# --------------------------------------------------------------------------
# What the writer saves
# --------------------------------------------------------------------------


def _set_of(pieces):
    columns = (Column(index=0, name="POP", declared_type="int", effective_type="int"),
               Column(index=1, name="state", role="geography"), Column(index=2, name="county", role="geography"))
    return StoredSet(target=Target(product=ACS5, level=COUNTY, measures=Variables(names=("POP",))), columns=columns,
                     segments=pieces)


def test_the_writer_saves_only_the_rows_a_set_holds(tmp_path):
    """A segment holding rows no piece of the set holds (rows the check
    before publication set aside) is written with the set's rows only, so
    the loader can require every row of a segment to belong to a leaf."""
    b = SegmentBuilder(3)
    pieces = [b.append([(str(10 * k + i), "10", f"{k}{i:02d}") for i in range(3)], range(3), partition=f"p{k + 1:06d}",
                       work=f"w{k + 1:06d}") for k in range(3)]
    b.seal()
    held = _set_of([pieces[0], pieces[2]])
    writer = A._Writer()
    counts, layout = A._set_layout(held, writer)
    assert counts == {"segments": 1, "ranges": 2, "fragments": 0, "fragment_rows": 0}
    assert layout["segments"][0]["n_rows"] == 6 and layout["partitions"] == ["p000001", "p000003"]
    whole = A._Writer()
    counts, layout = A._set_layout(_set_of(pieces), whole)
    assert layout["segments"][0]["n_rows"] == 9 and whole.pos > writer.pos


def test_an_open_segment_is_written_encoded(tmp_path):
    b = SegmentBuilder(3)
    piece = b.append([("1", "10", "001"), ("2", "10", "003")], range(3), partition="p000001", work="w000001")
    writer = A._Writer()
    _counts, layout = A._set_layout(_set_of([piece]), writer)
    # written in each column's smallest form; the open segment itself is left as it is
    assert [c["kind"] for c in layout["segments"][0]["columns"]] == ["int", "int", "text"] and not piece.segment.sealed


def test_rows_set_aside_at_publication_are_not_saved_and_the_rest_loads(tmp_path, monkeypatch, key):
    from cendat.engine import execute as reference

    case = county_case({"10": ["001", "003"], "44": ["001", "003"]}, name="aside")
    universe = case.universes[0]
    header = tuple(c.name for c in case.columns[0])
    rows = [tuple(row[universe.position(n)] for n in header) for row in universe.select([("state", ("44",))])]
    case.on("data", Rows(header, tuple(rows) + (rows[0],)), where={"state": "44"})
    monkeypatch.setattr(reference._Execution, "_one_per_place", lambda self, target: False)
    e = ReferenceEngine(Scenario(case), key)
    try:
        r = e.start(case.query).result(timeout=30)
    finally:
        e.close()
    assert not r.complete and r[0].n_rows == 2 and [f["kind"] for f in r.failures] == ["exception"]
    segment = r[0].pieces[0].segment
    assert segment.n_rows == 5  # the rows set aside are still in memory, held by no leaf
    # what the memory holds now: the whole segment, the rows set aside included
    assert r.retained_bytes == segment.nbytes + r[0]._rows.nbytes
    r.save(tmp_path / "a")
    assert Edit(tmp_path / "a").layout(0)["segments"][0]["n_rows"] == 2  # read, not saved
    with load_result(tmp_path / "a") as loaded:
        assert loaded[0].page(0, 2).rows == r[0].page(0, 2).rows and loaded.coverage == r.coverage
        held = loaded[0].pieces[0].segment
        assert held.n_rows == 2 and loaded.retained_bytes == held.nbytes + loaded[0]._rows.nbytes
        assert loaded.retained_bytes < r.retained_bytes
    assert abs(r.estimate_archive_bytes() - sum(p.stat().st_size for p in (tmp_path / "a").rglob("*") if p.is_file())) <= 64


def test_pieces_that_share_rows_or_run_outside_their_segment_are_problems():
    b = SegmentBuilder(3)
    a = b.append([("1", "10", "001"), ("2", "10", "003")], range(3), partition="p000001", work="w000001")
    b.seal()
    twin = type(a)(a.segment, 1, 1, "p000002", "w000002")
    outside = type(a)(a.segment, 1, 5, "p000003", "w000003")
    found = L._piece_problems(types.SimpleNamespace(sets=[_set_of([a, twin])]))
    assert found and "overlap" in found[0][1]
    found = L._piece_problems(types.SimpleNamespace(sets=[_set_of([outside])]))
    assert found and "outside" in found[0][1]
    assert L._piece_problems(types.SimpleNamespace(sets=[_set_of([a])])) == []
