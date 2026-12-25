"""Saving a result and loading it back: layout, losslessness, the overwrite
rule, leftovers, untrusted loading and closing."""

import hashlib
import json
import os
import shutil
import struct

import pytest

from cendat.contracts import ArchiveInfo, QueryError, QueryFileError, RetrySelector, RunState, RunStateError, assert_conserved
from cendat.engine import archive_info, ledger, load_result
from cendat.engine import archive as A
from cendat.testing import TEST_KEY, Fatal, MissingFeatures, ReferenceEngine, Retryable, Scenario, county_case, wide_case

from .fixtures.archives.editing import Edit, file_sum, read_ledger, section_start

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


def run(engine, case):
    return engine.start(case.query).result(timeout=10)


def same(a, b):
    assert a.query == b.query and a.run_id == b.run_id and a.parent_run_id == b.parent_run_id
    assert a.plan_digest == b.plan_digest and a.catalog_generation == b.catalog_generation
    assert a.started_at == b.started_at and a.finished_at == b.finished_at
    assert a.coverage == b.coverage and a.failures == b.failures and a.notices == b.notices
    assert a.complete == b.complete and a.policy_version == b.policy_version and a.capability_version == b.capability_version
    for x, y in zip(a.sets, b.sets):
        assert x.columns == y.columns and x.state == y.state and x.n_rows == y.n_rows
        if x.columns is None:
            continue
        assert x.page(0, x.n_rows).rows == y.page(0, y.n_rows).rows
        assert x.page(0, x.n_rows, typed=True).rows == y.page(0, y.n_rows, typed=True).rows
        assert [x.geoid(i) for i in range(x.n_rows)] == [y.geoid(i) for i in range(y.n_rows)]
        assert [(s.partition, s.work, s.n_rows) for s in x.segments] == [(s.partition, s.work, s.n_rows) for s in y.segments]
        assert [(f.id, f.work_id, f.partition, f.columns, f.page(0, f.n_rows).rows) for f in x.fragments] == [
            (f.id, f.work_id, f.partition, f.columns, f.page(0, f.n_rows).rows) for f in y.fragments
        ]
        if x.geometry is None:
            assert y.geometry is None
        else:
            assert sorted(x.geometry.features(), key=lambda f: f.geoid) == sorted(y.geometry.features(), key=lambda f: f.geoid)
            assert (x.geometry.matched_rows, x.geometry.unmatched_rows) == (y.geometry.matched_rows, y.geometry.unmatched_rows)
    va, vb = a.view(), b.view()
    assert va.page(0, va.n_rows).rows == vb.page(0, vb.n_rows).rows
    assert [va.row_id(i) for i in range(va.n_rows)] == [vb.row_id(i) for i in range(vb.n_rows)]


def test_save_and_load_are_lossless(engine, tmp_path):
    result = run(engine, engine.cases[0])
    assert not result.complete and result.failures and result.notices
    info = result.save(tmp_path / "a")
    assert isinstance(info, ArchiveInfo) and info.n_rows == sum(s.n_rows for s in result.sets) and not info.complete
    assert info.n_features == result[0].geometry.n_features and info.leftovers == ()
    loaded = load_result(tmp_path / "a")
    try:
        same(result, loaded)
        from cendat.contracts import obligation_problems, obligations

        owed = obligations(result.query, result.resolution, result.coverage.discoveries)
        assert obligation_problems(owed, loaded.coverage.partitions, loaded.coverage.work) == ()
    finally:
        loaded.close()


def test_fragments_survive_saving(engine, tmp_path):
    result = run(engine, engine.cases[1])
    assert result[0].fragments
    result.save(tmp_path / "w")
    with load_result(tmp_path / "w") as loaded:
        same(result, loaded)


def test_the_layout_on_disk(engine, tmp_path):
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    names = sorted(p.relative_to(tmp_path / "a").as_posix() for p in (tmp_path / "a").rglob("*") if p.is_file())
    assert names == ["geometry/0000.jsonl", "ledger.jsonl", "manifest.json", "sets/0000.bin"]
    manifest = json.loads((tmp_path / "a" / "manifest.json").read_text(encoding="utf-8"))
    for key in ("schema", "query", "run_id", "parent_run_id", "started_at", "finished_at", "policy_version",
                "capability_version", "ledger", "sets", "n_rows", "n_features", "files"):
        assert key in manifest
    ledger_records = read_ledger(tmp_path / "a" / "ledger.jsonl")
    assert ledger_records["work"][0]["attempts"] and len(ledger_records["work"]) == manifest["ledger"]["work"]
    assert len(ledger_records["failures"]) == len(result.failures) and len(ledger_records["notices"]) == len(result.notices)
    for entry in manifest["files"]:
        data = (tmp_path / "a" / entry["path"]).read_bytes()
        assert len(data) == entry["bytes"] and file_sum(entry["path"], data) == entry["sha256"]
    data = (tmp_path / "a" / "sets" / "0000.bin").read_bytes()
    assert data[:8] == A.SIGNATURE
    # the index of the blocks and the index of the places, each one page here
    # and the last of them ending where the trailer begins
    blocks, places = A.ROOT.iter_unpack(data[-A.TRAILER_BYTES:])
    assert blocks[4:] == (1, 1) and places[4:] == (1, len(result[0].pieces))
    assert blocks[0] + blocks[1] == places[0] and places[0] + places[1] == len(data) - A.TRAILER_BYTES
    layout = Edit(tmp_path / "a").layout(0)
    # one segment holds the rows of every reply; the index places them
    assert len(layout["segments"]) == manifest["sets"][0]["segments"] == 1
    assert manifest["sets"][0]["ranges"] == len(result[0].pieces) == len(layout["ranges"]) // 5


def test_the_key_never_reaches_an_archive(engine, tmp_path):
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    for p in (tmp_path / "a").rglob("*"):
        if p.is_file():
            assert TEST_KEY.encode() not in p.read_bytes().lower()


def test_the_size_estimate_is_close_to_what_is_written(engine, tmp_path):
    result = run(engine, engine.cases[0])
    estimate = result.estimate_archive_bytes()
    info = result.save(tmp_path / "a")
    assert abs(estimate - info.bytes_on_disk) <= 64


def test_an_existing_folder_is_replaced_only_when_asked(engine, tmp_path):
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    with pytest.raises(QueryError) as info:
        result.save(tmp_path / "a")
    assert info.value.codes == ("file.exists",)
    (tmp_path / "a" / "stale.txt").write_text("old")
    second = run(engine, engine.cases[1])
    with pytest.raises(QueryFileError) as refused:  # not only what an archive holds: left untouched
        second.save(tmp_path / "a", overwrite=True)
    assert refused.value.codes == ("file.exists",) and (tmp_path / "a" / "stale.txt").exists()
    assert archive_info(tmp_path / "a").query == result.query
    (tmp_path / "a" / "stale.txt").unlink()
    second.save(tmp_path / "a", overwrite=True)
    assert archive_info(tmp_path / "a").query == second.query
    assert sorted(os.listdir(tmp_path)) == ["a"]
    (tmp_path / "f").write_text("a file")
    with pytest.raises(QueryError):
        result.save(tmp_path / "f", overwrite=True)
    with pytest.raises(QueryFileError) as missing:
        result.save(tmp_path / "no" / "such")
    assert missing.value.codes == ("file.not_found",)


def test_a_failed_save_leaves_nothing_behind(engine, tmp_path, monkeypatch):
    result = run(engine, engine.cases[0])

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(A, "_write_file", boom)
    with pytest.raises(QueryFileError) as info:  # the library's error, not a bare OSError
        result.save(tmp_path / "a")
    assert info.value.codes == ("file.damaged",) and "OSError" in str(info.value)
    assert os.listdir(tmp_path) == []


def test_a_failed_swap_puts_the_old_archive_back(engine, tmp_path, monkeypatch):
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    real = os.rename
    calls = []

    def flaky(src, dst):
        calls.append((str(src), str(dst)))
        if len(calls) == 2:
            raise OSError("in use")
        return real(src, dst)

    monkeypatch.setattr(A, "_rename", flaky)
    with pytest.raises(QueryFileError) as info:
        result.save(tmp_path / "a", overwrite=True)
    assert info.value.codes == ("file.damaged",) and "back where it was" in str(info.value)
    monkeypatch.setattr(A, "_rename", real)
    assert sorted(os.listdir(tmp_path)) == ["a"]
    assert archive_info(tmp_path / "a").n_rows == sum(s.n_rows for s in result.sets)


def test_leftovers_are_ignored_by_load_and_reported_by_info(engine, tmp_path):
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    (tmp_path / ".a.tmp-0badf00d").mkdir()
    (tmp_path / ".a.old-12345678").mkdir()
    (tmp_path / ".b.tmp-00000000").mkdir()
    info = archive_info(tmp_path / "a")
    assert sorted(os.path.basename(x) for x in info.leftovers) == [".a.old-12345678", ".a.tmp-0badf00d"]
    with load_result(tmp_path / "a") as loaded:
        assert loaded.run_id == result.run_id


def test_closing_releases_the_files_and_reads_then_fail(engine, tmp_path):
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    loaded = load_result(tmp_path / "a")
    holder = loaded.holders[0]
    loaded.close()
    assert holder.closed
    with pytest.raises(RunStateError):
        loaded[0].page(0, 1)
    shutil.rmtree(tmp_path / "a")


def test_a_retry_of_a_loaded_result_keeps_its_rows_readable_after_the_parent_closes(engine, tmp_path):
    case = engine.cases[0]
    result = run(engine, case)
    result.save(tmp_path / "a")
    loaded = load_result(tmp_path / "a")
    child = engine.retry(loaded, which=RetrySelector(what="data")).result(timeout=10)
    loaded.close()
    assert not loaded.holders and child.holders
    assert child[0].page(0, child[0].n_rows).rows
    holder = child.holders[0]
    child.close()
    assert holder.closed


def test_closing_a_loaded_parent_while_its_retry_waits_does_not_break_the_retry(engine, tmp_path):
    from cendat.testing import Gate, Stall

    case = engine.cases[0]
    result = run(engine, case)
    result.save(tmp_path / "a")
    loaded = load_result(tmp_path / "a")
    holder = loaded.holders[0]
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "44"})
    retry = engine.retry(loaded, which=RetrySelector(what="data"))
    assert gate.wait_entered(5)
    loaded.close()  # takes effect for the caller at once...
    with pytest.raises(RunStateError):
        loaded[0].page(0, 1)
    assert not holder.closed  # ...while the retry's lease keeps the files open
    gate.release()
    assert retry.wait(10) and retry.state.terminal and retry.state != RunState.CANCELLED
    child = retry.result()
    assert child[0].page(0, child[0].n_rows).rows and not loaded.holders
    assert not holder.closed  # the child holds the files it shares
    child.close()
    assert holder.closed


def test_a_closed_loaded_result_cannot_be_retried(engine, tmp_path):
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    loaded = load_result(tmp_path / "a")
    loaded.close()
    with pytest.raises(RunStateError):
        engine.retry(loaded)


def test_retrying_a_loaded_result_recompiles_from_the_query_and_the_ledger(engine, tmp_path):
    case = engine.cases[0]
    result = run(engine, case)
    result.save(tmp_path / "a")
    # A stored request that does not ask for its set's columns disagrees
    # with the folder itself, and is refused.
    shutil.copytree(tmp_path / "a", tmp_path / "t")
    with Edit(tmp_path / "t") as e:
        for w in e.ledger["work"]:
            if w["work"]["request"] and w["work"]["request"]["endpoint"] == "data":
                w["work"]["request"]["get"] = ["TAMPERED"]
    with pytest.raises(QueryFileError) as info:
        load_result(tmp_path / "t")
    assert info.value.codes == ("file.damaged",) and "asks for" in str(info.value)
    # The requests are history: a retry re-makes its plan from the query.
    with load_result(tmp_path / "a") as loaded:
        before = len(engine.sent)
        child = engine.retry(loaded).result(timeout=10)
        sends = engine.sent[before:]
        assert sends and all("TAMPERED" not in s.get for s in sends)
        assert child.parent_run_id == loaded.run_id
        child.close()


# --------------------------------------------------------------------------
# Untrusted loading
# --------------------------------------------------------------------------


@pytest.fixture
def saved(engine, tmp_path):
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    return tmp_path / "a"


def codes_of(folder):
    with pytest.raises(QueryFileError) as info:
        load_result(folder)
    return info.value.codes


def rewrite(folder, change):
    path = folder / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    change(manifest)
    path.write_text(json.dumps(manifest), encoding="utf-8")


def test_a_missing_archive_manifest_or_file_is_missing(tmp_path, saved):
    assert codes_of(tmp_path / "nope") == ("file.not_found",)
    (tmp_path / "plain").write_text("x")
    assert codes_of(tmp_path / "plain") == ("file.not_found",)
    os.remove(saved / "sets" / "0000.bin")
    assert codes_of(saved) == ("file.not_found",)
    os.remove(saved / "manifest.json")
    assert codes_of(saved) == ("file.not_found",)


def test_a_changed_byte_is_damage(saved):
    path = saved / "sets" / "0000.bin"
    data = bytearray(path.read_bytes())
    data[-1] ^= 0xFF
    path.write_bytes(bytes(data))
    assert codes_of(saved) == ("file.damaged",)


def test_a_changed_length_is_damage(saved):
    with open(saved / "geometry" / "0000.jsonl", "ab") as f:
        f.write(b"\n")
    assert codes_of(saved) == ("file.damaged",)


def test_a_newer_schema_is_told_apart(saved):
    rewrite(saved, lambda m: m.update(schema=99))
    assert codes_of(saved) == ("file.newer_schema",)
    with pytest.raises(QueryFileError):
        archive_info(saved)


@pytest.mark.parametrize(
    "change,code",
    [
        (lambda m: m.update(extra=1), "file.unknown_field"),
        (lambda m: m.pop("ledger"), "file.missing_field"),
        (lambda m: m["ledger"].update(work=m["ledger"]["work"] + 1), "file.damaged"),
        (lambda m: m["ledger"].update(notices=-1), "file.malformed"),
        (lambda m: m.update(kind="something else"), "file.malformed"),
        (lambda m: m.update(schema="1"), "file.malformed"),
        (lambda m: m.update(created_at="yesterday"), "file.malformed"),
        (lambda m: m.update(files=[{"path": "../../etc/passwd", "bytes": 1, "sha256": "0" * 64}]), "file.malformed"),
        (lambda m: m.update(files=[{"path": "sets/0000.bin"}]), "file.missing_field"),
        (lambda m: m.update(files=m["files"] + m["files"][:1]), "file.malformed"),
        (lambda m: m["files"][0].update(sha256="xyz"), "file.malformed"),
        (lambda m: m["files"][0].update(bytes=-1), "file.malformed"),
        (lambda m: m.update(files="all"), "file.malformed"),
        (lambda m: m.update(sets=m["sets"][:0]), "file.damaged"),
        (lambda m: m["sets"][0].update(target=5), "file.malformed"),
        (lambda m: m["sets"][0].update(state="great"), "file.malformed"),
        (lambda m: m["sets"][0].update(n_rows=1), "file.damaged"),
        (lambda m: m["sets"][0].update(file="sets/0009.bin"), "file.damaged"),
        (lambda m: m["sets"][0]["geometry"].update(file="geometry/0009.jsonl"), "file.damaged"),
        (lambda m: m["sets"][0].update(segments=m["sets"][0]["segments"] + 1), "file.damaged"),
        (lambda m: m["sets"][0].update(ranges=m["sets"][0]["ranges"] - 1), "file.damaged"),
        (lambda m: m["sets"][0].update(fragment_rows=3), "file.damaged"),
        (lambda m: m["sets"][0]["columns"][0].update(index=7), "file.damaged"),
        (lambda m: m["sets"][0].update(columns=[{"index": 0}]), "file.missing_field"),
        (lambda m: m.update(run_id=""), "file.malformed"),
        (lambda m: m.update(complete="yes"), "file.malformed"),
    ],
)
def test_a_manifest_that_cannot_be_trusted_is_refused(saved, change, code):
    rewrite(saved, change)
    assert code in codes_of(saved)


FRAGMENT = {"set": 0, "id": "f000001", "work": "w000001", "partition": "p000001", "columns": [], "rows": 0, "blocks": 1}


def _add_fragment(e, fragment):
    e.ledger["fragments"].append(fragment)
    e.manifest["sets"][0]["fragments"] += 1


def _set_byte(e, at, value):
    e.blocks(0)[0][at] = value


@pytest.mark.parametrize(
    "change,code",
    [
        # the data file's blocks and index, with their sums and the inventory made to agree
        (lambda e: e.layout(0)["partitions"].__setitem__(0, "p999999"), "file.damaged"),
        (lambda e: e.layout(0)["segments"][0].update(columns=[]), "file.damaged"),
        (lambda e: e.layout(0)["partitions"].__setitem__(0, None), "file.damaged"),
        (lambda e: e.layout(0)["works"].__setitem__(0, "job 1"), "file.malformed"),
        (lambda e: e.layout(0)["segments"][0].update(n_rows=e.layout(0)["segments"][0]["n_rows"] + 3), "file.damaged"),
        (lambda e: _set_byte(e, 0, 9), "file.damaged"),  # a column of no known kind
        (lambda e: e.layout(0)["ranges"].__setitem__(3, -1), "file.damaged"),
        (lambda e: e.layout(0)["ranges"].__setitem__(4, "x"), "file.damaged"),
        # the ledger's record of a fragment
        (lambda e: _add_fragment(e, "x"), "file.malformed"),
        (lambda e: _add_fragment(e, {**FRAGMENT, "extra": 1}), "file.unknown_field"),
        (lambda e: _add_fragment(e, {k: v for k, v in FRAGMENT.items() if k != "blocks"}), "file.missing_field"),
        (lambda e: _add_fragment(e, {**FRAGMENT, "blocks": "1"}), "file.malformed"),
        (lambda e: _add_fragment(e, {**FRAGMENT, "blocks": 0}), "file.damaged"),
        (lambda e: _add_fragment(e, FRAGMENT), "file.damaged"),  # one whose block the file does not hold
        # the ledger, with the manifest's counts and the checksum made to agree
        (lambda e: e.ledger["partitions"][0]["partition"].update(id="bad id"), "file.malformed"),
        (lambda e: e.ledger["work"].reverse(), "file.damaged"),
        (lambda e: e.ledger["intents"].clear(), "file.damaged"),
    ],
)
def test_a_data_file_or_ledger_that_cannot_be_trusted_is_refused(saved, change, code):
    with Edit(saved) as e:
        change(e)
    assert code in codes_of(saved)


def _first_column(e, kind):
    return next(c for seg in e.layout(0)["segments"] for c in seg["columns"] if c["kind"] == kind)


def _head(e, kind, field, value):
    """Change one field of the head of the first column of a kind, in the
    block's bytes: its kind, item size, flags, rows, values or text."""
    k, seg = next((k, seg) for k, seg in enumerate(e.layout(0)["segments"]) if any(c["kind"] == kind for c in seg["columns"]))
    block = e.blocks(0)[k]
    j = next(j for j, c in enumerate(seg["columns"]) if c["kind"] == kind)
    at, form = {"item": (1, "<B"), "flags": (2, "<H"), "rows": (4, "<I"), "values": (8, "<I"), "text": (12, "<I")}[field]
    struct.pack_into(form, block, section_start(block, j) + at, value)


@pytest.fixture
def saved_with_a_dictionary(key, tmp_path):
    """A saved result of forty counties of one state: its state column is
    a dictionary (one value, forty one-byte codes), its smallest form."""
    case = county_case({"10": [f"{i:03d}" for i in range(1, 81, 2)]})
    engine = ReferenceEngine(Scenario(case), key)
    try:
        result = engine.start(case.query).result(timeout=10)
        result.save(tmp_path / "a")
        result.close()
    finally:
        engine.close()
    return tmp_path / "a"


@pytest.mark.parametrize(
    "change",
    [
        lambda e: _head(e, "dict", "rows", 41),
        lambda e: _head(e, "dict", "rows", 10**9),
        lambda e: _head(e, "dict", "values", 10**6),
        lambda e: _head(e, "dict", "values", 0),
        lambda e: _head(e, "dict", "text", 2**32 - 1),
        lambda e: _head(e, "dict", "item", 3),
        lambda e: _head(e, "dict", "flags", 0),  # its text is ASCII, and says it is not
        lambda e: _first_column(e, "dict").update(codes=_first_column(e, "dict")["codes"][:-8]),
        lambda e: _first_column(e, "dict")["codes"].__setitem__(0, 200),
        lambda e: _first_column(e, "dict").update(values=[]),
        lambda e: _first_column(e, "dict").update(values=[None]),
        lambda e: e.layout(0)["ranges"].__setitem__(3, 3),
        lambda e: e.layout(0)["ranges"].extend([0, 0, 0, 0, 5]),
    ],
)
def test_buffers_outside_their_file_or_out_of_range_are_damage(saved_with_a_dictionary, change):
    saved = saved_with_a_dictionary
    with Edit(saved) as e:
        change(e)
    with pytest.raises(QueryFileError):
        load_result(saved)


def test_text_and_integer_buffers_are_checked(engine, tmp_path):
    case = county_case({"10": ["001", "003", "005"]}, variables=("B01001_001E",), geoids=False, name="text")
    rows = engine.start(engine.cases[0].query)  # keep the engine busy with something real
    rows.result(timeout=10)
    from cendat.contracts import ALL, Attempt, Column, Expectation, Partition, WorkRecord, Work, intents_for
    from cendat.engine.store import Segment, StoredResult, StoredSet
    from cendat.engine import planner as P

    big = [str(10**6 + i * 7) for i in range(300)]
    text = [f"name {i}" for i in range(300)]
    seg = Segment.from_rows(list(zip(big, text, ["10"] * 300, [f"{i:03d}" for i in range(300)])), range(4), partition="p000001", work="w000001")
    assert [c.kind for c in seg.columns][:2] == ["int", "text"]
    base = rows.result()
    cols = (Column(index=0, name="B01001_001E", declared_type="int", effective_type="int"), Column(index=1, name="NAME", role="name"),
            Column(index=2, name="state", role="geography"), Column(index=3, name="county", role="geography"))
    # A result of its own whose ledger agrees with its rows: one wildcard
    # leaf answered by one request.
    q = case.query
    leaf = Partition(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL)
    request = P.data_request(q.targets[0], leaf.path, ALL, ("B01001_001E", "NAME"))
    record = WorkRecord(work=Work(id="w000001", kind="data", partitions=("p000001",), request=request,
                                  expects=Expectation(columns=tuple(c.name for c in cols), path=leaf.path, codes=ALL)),
                        state="answered", attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="ok", rows=300),), rows=300)
    coverage = ledger.build_coverage(intents_for(q), [leaf], [record], rows={"p000001": 300})
    from cendat.contracts import Resolution

    resolution = Resolution(wildcards=(("state",),), unique_rows=(True,), geometry=(True,))
    synthetic = StoredResult(resolution=resolution, run_id=base.run_id, parent_run_id=None, query=q, plan_digest=base.plan_digest,
                             catalog_generation=1, started_at=base.started_at, finished_at=base.finished_at,
                             sets=(StoredSet(target=q.targets[0], columns=cols, segments=[seg]),),
                             coverage=coverage)
    synthetic.save(tmp_path / "s")
    with load_result(tmp_path / "s") as loaded:
        assert loaded[0].page(0, 300).rows == synthetic[0].page(0, 300).rows
        assert loaded[0].column(0, typed=True)[:2] == (1000000, 1000007)

    def column(e, j):
        return e.layout(0)["segments"][0]["columns"][j]

    for change in (
        lambda e: column(e, 1).update(ends=column(e, 1)["ends"][:-2]),
        lambda e: column(e, 1).update(blob=column(e, 1)["blob"][:2]),
        lambda e: column(e, 1).update(blob=""),
        lambda e: _head(e, "text", "flags", 0),
        lambda e: _head(e, "text", "text", 2**32 - 1),
        lambda e: _head(e, "int", "item", 8),
        lambda e: column(e, 0).update(data=column(e, 0)["data"][:-2]),
    ):
        shutil.copytree(tmp_path / "s", tmp_path / "t")
        with Edit(tmp_path / "t") as e:
            change(e)
        with pytest.raises(QueryFileError):
            load_result(tmp_path / "t")
        shutil.rmtree(tmp_path / "t")


def test_a_damaged_feature_line_is_damage(saved):
    path = saved / "geometry" / "0000.jsonl"
    path.write_bytes(b"not json\n")
    data = path.read_bytes()
    rewrite(saved, lambda m: [f.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest()) for f in m["files"] if f["path"].startswith("geometry/")])
    assert codes_of(saved) == ("file.damaged",)


def test_a_bad_signature_is_damage(saved):
    path = saved / "sets" / "0000.bin"
    data = b"XXXXXXXX" + path.read_bytes()[8:]
    path.write_bytes(data)
    rewrite(saved, lambda m: [f.update(sha256=file_sum(f["path"], data)) for f in m["files"] if f["path"].startswith("sets/")])
    with pytest.raises(QueryFileError, match="does not begin with the archive signature"):
        load_result(saved)


def _can_symlink(tmp_path):
    """Windows may refuse to create links without a privilege."""
    target = tmp_path / "probe-target"
    target.write_bytes(b"")
    try:
        os.symlink(target, tmp_path / "probe-link")
    except (OSError, NotImplementedError, AttributeError):
        return False
    finally:
        target.unlink()
    (tmp_path / "probe-link").unlink()
    return True


def test_symbolic_links_are_refused(saved, tmp_path):
    if not _can_symlink(tmp_path):
        pytest.skip("this system does not let the tests create symbolic links")
    outside = tmp_path / "outside.bin"
    shutil.copy(saved / "sets" / "0000.bin", outside)
    os.remove(saved / "sets" / "0000.bin")
    os.symlink(outside, saved / "sets" / "0000.bin")
    assert codes_of(saved) == ("file.damaged",)
    os.remove(saved / "sets" / "0000.bin")
    shutil.copy(outside, saved / "sets" / "0000.bin")
    shutil.move(str(saved / "sets"), str(tmp_path / "real_sets"))
    os.symlink(tmp_path / "real_sets", saved / "sets", target_is_directory=True)
    assert codes_of(saved) == ("file.damaged",)
    os.symlink(saved, tmp_path / "link", target_is_directory=True)
    assert codes_of(tmp_path / "link") == ("file.not_found",)
    os.rmdir(saved / "sets") if os.name == "nt" else os.remove(saved / "sets")
    shutil.move(str(tmp_path / "real_sets"), str(saved / "sets"))
    manifest = saved / "manifest.json"
    shutil.move(str(manifest), str(tmp_path / "m.json"))
    os.symlink(tmp_path / "m.json", manifest)
    assert codes_of(saved) == ("file.damaged",)


def test_limits(saved, monkeypatch):
    monkeypatch.setattr(A, "MAX_FILES", 1)
    assert codes_of(saved) == ("query.too_large",)
    monkeypatch.setattr(A, "MAX_FILES", 100)
    monkeypatch.setattr(A, "MAX_MANIFEST_BYTES", 10)
    assert codes_of(saved) == ("query.too_large",)
    monkeypatch.setattr(A, "MAX_MANIFEST_BYTES", 10**9)
    monkeypatch.setattr(A, "MAX_GEOMETRY_LINE", 4)
    assert codes_of(saved) == ("query.too_large",)


def test_a_directory_where_a_data_file_should_be_is_damage(saved):
    os.remove(saved / "sets" / "0000.bin")
    (saved / "sets" / "0000.bin").mkdir()
    assert codes_of(saved) == ("file.damaged",)


def test_archive_info_reads_the_manifest_only(saved):
    os.remove(saved / "sets" / "0000.bin")
    info = archive_info(saved)
    assert info.schema == 6 and info.path == str(saved) and info.bytes_on_disk > 0
    assert info.created_at.utcoffset().total_seconds() == 0


def test_a_cancelled_before_plan_result_saves_and_loads(engine, tmp_path):
    from cendat.testing import Gate, Stall

    case = engine.cases[0]
    gate = Gate()
    case.on("metadata", Stall(gate))
    r = engine.start(case.query)
    assert gate.wait_entered(5)
    r.cancel()
    result = r.result(timeout=5)
    assert r.state == RunState.CANCELLED and result[0].columns is None
    result.save(tmp_path / "c")
    with load_result(tmp_path / "c") as loaded:
        same(result, loaded)


def test_a_retryable_scenario_retry_after_loading_completes(key, tmp_path):
    case = county_case({"10": ["001", "003"]})
    case.on("data", *[Retryable()] * 4)
    e = ReferenceEngine(Scenario(case), key)
    try:
        first = e.start(case.query).result(timeout=5)
        first.save(tmp_path / "r")
        with load_result(tmp_path / "r") as loaded:
            second = e.retry(loaded).result(timeout=5)
            assert second.complete and second[0].n_rows == 2
            second.close()
    finally:
        e.close()


def test_a_fragment_without_a_good_id_is_refused(engine, tmp_path):
    result = run(engine, engine.cases[1])
    result.save(tmp_path / "w")
    with Edit(tmp_path / "w") as e:
        e.layout(0)["fragments"][0].update(id="w000002")
    assert codes_of(tmp_path / "w") == ("file.malformed",)


def test_the_inventory_uses_forward_slashes_whatever_the_platform(saved):
    manifest = json.loads((saved / "manifest.json").read_text(encoding="utf-8"))
    paths = [f["path"] for f in manifest["files"]] + [s["file"] for s in manifest["sets"] if s["file"]]
    paths += [s["geometry"]["file"] for s in manifest["sets"] if s["geometry"]]
    assert paths and all(("/" in p or p == "ledger.jsonl") and "\\" not in p for p in paths)


@pytest.mark.parametrize("path", ["sets\\0000.bin", "geometry\\0000.jsonl", "sets/../sets/0000.bin", "/sets/0000.bin", "C:/sets/0000.bin"])
def test_an_inventory_path_that_is_not_plain_forward_slashes_is_refused(saved, path):
    rewrite(saved, lambda m: m["files"][0].update(path=path))
    assert codes_of(saved) == ("file.malformed",)
