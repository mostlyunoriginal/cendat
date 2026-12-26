"""Every byte of an archive's folder is under a sum: the manifest under its own,
the data files down to each block; and what the loader is told of a block it
holds the block to."""

import hashlib
import json
import tracemalloc

import pytest

from cendat.contracts import QueryFileError
from cendat.engine import archive as A
from cendat.engine import archive_info, load_result
from cendat.testing import ReferenceEngine, Scenario, large_case

from .fixtures.archives import editing
from .fixtures.archives.editing import Edit, write_manifest


@pytest.fixture
def folder(key, tmp_path):
    """Two blocks of rows, of 6 columns, and one leaf each."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("cendat.engine.store.SEGMENT_ROWS", 20)
        case = large_case(40, n_measures=2, counties=2)
        engine = ReferenceEngine(Scenario(case), key)
        try:
            with engine.start(case.query).result(timeout=10) as result:
                assert len({id(p.segment) for p in result[0].pieces}) == 2
                result.save(tmp_path / "a")
        finally:
            engine.close()
    return tmp_path / "a"


def refused(folder, *words, codes=("file.damaged",), **kw):
    with pytest.raises(QueryFileError) as info:
        load_result(folder, **kw)
    assert info.value.codes == codes, info.value
    for w in words:
        assert w in str(info.value), info.value


# --------------------------------------------------------------------------
# The manifest
# --------------------------------------------------------------------------


@pytest.mark.parametrize("mask", [0x01, 0x10])
def test_every_byte_of_the_manifest_changed_is_refused(folder, mask):
    path = folder / "manifest.json"
    data = path.read_bytes()
    codes = set()
    for at in range(len(data)):
        path.write_bytes(data[:at] + bytes([data[at] ^ mask]) + data[at + 1:])
        for read in (load_result, archive_info):
            with pytest.raises(QueryFileError) as info:
                read(folder)
            codes |= set(info.value.codes)
        assert not A.is_archive_folder(folder)
    assert codes <= A.ARCHIVE_CODES and "file.damaged" in codes
    path.write_bytes(data)
    load_result(folder).close()


def test_the_sum_is_of_what_the_manifest_says_not_of_how_it_is_laid_out(folder):
    path = folder / "manifest.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["sum"] == editing.manifest_sum(document) == A.manifest_sum(document) and list(document)[-1] == "sum"
    for text in (json.dumps(document, indent=2), json.dumps(dict(reversed(document.items()))), json.dumps(document, ensure_ascii=True)):
        for ends in ("\n", "\r\n"):
            data = text.replace("\n", ends).encode("utf-8")
            path.write_bytes(data)
            load_result(folder).close()
            assert archive_info(folder).n_rows == document["n_rows"] and A.is_archive_folder(folder)


def test_every_value_of_the_manifest_changed_is_refused(folder):
    """Each to another of its own kind, wherever it is, however it is laid
    out."""
    path = folder / "manifest.json"
    original = json.loads(path.read_text(encoding="utf-8"))

    def places(value, at=()):
        if isinstance(value, (dict, list)) and value:
            for k in value if isinstance(value, dict) else range(len(value)):
                yield from places(value[k], (*at, k))
        else:
            yield at

    def other(value):
        if isinstance(value, bool):
            return not value
        if isinstance(value, int):
            return value + 1
        return value + "x" if isinstance(value, str) else "x"

    every = [at for at in places(original) if at not in (("sum",), ("schema",), ("kind",))]
    assert len(every) > 60
    for at in every:
        document = json.loads(json.dumps(original))
        holder = document
        for k in at[:-1]:
            holder = holder[k]
        holder[at[-1]] = other(holder[at[-1]])
        path.write_text(json.dumps(document, indent=1), encoding="utf-8")
        refused(folder, "its own checksum")


def test_a_manifest_without_its_sum_or_with_another_is_refused(folder):
    path = folder / "manifest.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    for value in ("0" * 64, document["sum"].upper(), None, 5, [document["sum"]]):
        path.write_text(json.dumps({**document, "sum": value}), encoding="utf-8")
        refused(folder, "its own checksum")
    del document["sum"]
    path.write_text(json.dumps(document), encoding="utf-8")
    refused(folder, "'sum'", codes=("file.missing_field",))


def test_the_sum_is_compared_before_anything_else_is_believed(folder, monkeypatch):
    path = folder / "manifest.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["query"] = "nonsense"
    path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(A, "_parse_manifest", lambda _d: pytest.fail("read"))
    refused(folder, "its own checksum")


# --------------------------------------------------------------------------
# The data file
# --------------------------------------------------------------------------


def _offsets(folder):
    data = (folder / "sets" / "0000.bin").read_bytes()
    blocks, _places = A.ROOT.iter_unpack(data[-A.TRAILER_BYTES:])
    return data, [(int(o), int(n)) for o, n, *_ in editing._entries(data, blocks)]


@pytest.mark.parametrize("from_disk", [False, True])
def test_a_block_is_compared_with_the_digest_its_index_holds(folder, from_disk):
    """A number changed and the block's own sums made right: the block is
    whole in itself, and is not the one that was saved."""
    data, blocks = _offsets(folder)
    offset, length = blocks[1]
    block = bytearray(data[offset:offset + length])
    segment = editing.split_block(block)
    column = next(c for c in segment["columns"] if c["kind"] == "int")
    column["data"][0] += 1
    changed = editing.join_block(segment)
    assert len(changed) == length and changed != bytes(block)
    (folder / "sets" / "0000.bin").write_bytes(data[:offset] + changed + data[offset + length:])
    refused(folder, "does not match its digest", from_disk=from_disk)


@pytest.mark.parametrize("from_disk", [False, True])
@pytest.mark.parametrize("wider", [False, True])
def test_a_block_has_the_columns_of_its_set(folder, wider, from_disk):
    with Edit(folder) as e:
        columns = e.layout(0)["segments"][0]["columns"]
        columns.append(json.loads(json.dumps(columns[-1]))) if wider else columns.pop()
    refused(folder, "another number of columns", from_disk=from_disk)


def test_a_file_of_another_result_is_not_taken_for_this_ones(folder, key, tmp_path):
    """Whole in itself down to its trailer, and of the same length: only the
    manifest's sum tells."""
    with Edit(folder) as e:
        e.layout(0)  # written again by the same hand as the other
    data, _blocks = _offsets(folder)
    with Edit(folder) as e:
        e.layout(0)["segments"][0]["columns"][0]["data"][0] += 1
    other = (folder / "sets" / "0000.bin").read_bytes()
    load_result(folder).close()
    assert len(other) == len(data) and other != data
    (folder / "sets" / "0000.bin").write_bytes(data)
    refused(folder, "checksum does not match the manifest", from_disk=False)
    refused(folder, "checksum does not match the manifest", from_disk=True)


def test_the_signature_is_compared_byte_by_byte(folder):
    """No sum covers it."""
    data, _blocks = _offsets(folder)
    for at in range(len(A.SIGNATURE)):
        (folder / "sets" / "0000.bin").write_bytes(data[:at] + bytes([data[at] ^ 1]) + data[at + 1:])
        refused(folder, "signature")


def test_two_leaves_cannot_hold_the_same_rows(folder):
    with Edit(folder) as e:
        ranges = e.layout(0)["ranges"]
        ranges[5:10] = [*ranges[5:7], *ranges[2:5]]  # the second leaf's rows are the first's
    refused(folder, "overlap or leave rows out")


def test_a_page_of_an_index_is_used_once(folder):
    data, _blocks = _offsets(folder)
    document = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    (digest,) = [f["sha256"] for f in document["files"] if f["path"].startswith("sets/")]
    read = A._DataFile(A.MemorySource(data), "sets/0000.bin", len(data), digest)
    read._seen(read.blocks.page)
    with pytest.raises(QueryFileError, match="a page of an index twice"):
        read._seen(read.blocks.page)
    read._seen(read.places.page)


@pytest.mark.parametrize("from_disk", [False, True])
def test_a_block_longer_than_its_file_costs_no_memory(folder, monkeypatch, from_disk):
    """64 MiB is as long as a block may be; every sum above it is right."""
    data, _blocks = _offsets(folder)
    blocks, layout = editing.split_data(data)
    real = editing.join_block

    def longer(segment):
        columns = segment["columns"]
        if len(columns) == 4:  # the index of the blocks: offset, length, rows, digest
            lengths = editing._cells(columns[1])
            columns = [columns[0], editing._texts([str(64 * 1024 * 1024), *lengths[1:]]), *columns[2:]]
            segment = {**segment, "columns": columns}
        return real(segment)

    with monkeypatch.context() as patch:
        patch.setattr(editing, "join_block", longer)
        (folder / "sets" / "0000.bin").write_bytes(editing.join_data(blocks, layout))
    document = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    editing.rehash(folder, document)
    write_manifest(folder, document)
    refused(folder, "past the file's end", from_disk=from_disk)
    tracemalloc.start()
    try:
        refused(folder, from_disk=from_disk)
        assert tracemalloc.get_traced_memory()[1] < 8 * 1024 * 1024
    finally:
        tracemalloc.stop()


# --------------------------------------------------------------------------
# A fragment
# --------------------------------------------------------------------------


@pytest.mark.parametrize("rows, blocks", [(1, 0), (0, 0), (1, 2), (0, 2)])
def test_a_fragment_is_in_one_block_at_least_and_none_is_empty(rows, blocks):
    record = {"set": 0, "id": "f000001", "work": "w000001", "partition": "p000001", "columns": [], "rows": rows, "blocks": blocks}
    with pytest.raises(QueryFileError, match="at least one block"):
        A._read_fragment(None, record, ("fragments", 0))
    assert A._read_fragment(None, {**record, "rows": 2, "blocks": 2}, ("fragments", 0)).blocks == 2


def test_a_sum_that_covers_every_file(folder):
    """The chain: the manifest's own sum, the manifest's of every file, of a
    data file its trailer's."""
    document = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    listed = {f["path"]: f for f in document["files"]}
    assert {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} == {"manifest.json", *listed}
    for path, entry in listed.items():
        data = (folder / path).read_bytes()
        summed = data[-A.TRAILER_BYTES:] if path.startswith("sets/") else data
        assert entry["bytes"] == len(data) and entry["sha256"] == hashlib.sha256(summed).hexdigest()
