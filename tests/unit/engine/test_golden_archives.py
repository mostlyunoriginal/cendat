"""Archives across versions: the golden archives kept with the tests are read
by the current code, cell for cell, and the incomplete one is retried to
completion; regenerating them gives the same bytes, so a change of format
shows up as a difference."""

import filecmp
from pathlib import Path

import pytest

from cendat.engine import load_result
from cendat.engine import archive as A

from .fixtures.archives import make_golden_archives as G
from .fixtures.archives.editing import write_manifest

HERE = Path(G.__file__).resolve().parent


def _files(folder):
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def test_the_archive_format_version_is_stated():
    assert A.ARCHIVE_SCHEMA == 7 and A.ARCHIVE_MIGRATIONS == {} and A.DEVELOPMENT_SCHEMAS == {1, 2, 3, 4, 5, 6}
    for name in G.NAMES:
        assert (HERE / name / "manifest.json").is_file()


@pytest.mark.parametrize("name", G.NAMES)
def test_regenerating_a_golden_archive_gives_the_same_bytes(tmp_path, name):
    G.make(tmp_path)
    committed, fresh = HERE / name, tmp_path / name
    assert _files(committed) == _files(fresh)
    for relative in _files(committed):
        assert filecmp.cmp(committed / relative, fresh / relative, shallow=False), relative


def _expected_rows(case):
    """The rows the case's universe holds, in the result's column order."""
    universe = case.universes[0]
    names = [c.name for c in case.columns[0]]
    return sorted(tuple(row[universe.position(n)] for n in names) for row in universe.rows)


def test_the_complete_archive_with_boundaries_reads_back():
    case = G.cases()["complete_geometry"]
    result = load_result(HERE / "complete_geometry")
    try:
        assert result.complete and result.run_id == "r-0000000000000001" and result.failures == ()
        s = result.sets[0]
        assert [c.name for c in s.columns] == ["B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county"]
        assert [c.added_for for c in s.columns] == [None, None, None, "geometry", None, None]
        assert sorted(s.page(0, s.n_rows).rows) == _expected_rows(case)
        assert s.column("B01001_001E", typed=True)[:2] == (100010, 100030)
        assert s.geometry.n_features == 5 and s.geometry.unmatched_rows == 0
        for row in range(s.n_rows):
            geoid = s.geoid(row)
            assert s.geometry.feature(geoid).geojson == case.features[0][geoid].geojson
            assert row in s.geometry.rows(geoid)
    finally:
        result.close()


def test_the_incomplete_archive_reads_back_and_is_retried_to_completion():
    result = load_result(HERE / "incomplete")
    engine = G.engine(fault=False, prefix="11111111")
    try:
        assert not result.complete and result.sets[0].state == "partial"
        (unresolved,) = [pc for pc in result.coverage.partitions if pc.is_leaf and pc.unresolved]
        assert unresolved.partition.path == (("state", "44"),) and unresolved.columns_unresolved
        (fragment,) = result.sets[0].fragments
        assert fragment.partition == unresolved.id and fragment.n_rows == 1
        # the chunk that failed, and the join that could not run, both bear on it
        assert [f.kind for f in result.failures] == ["error_object", "not_attempted"]
        assert all(f.partition_ids == (unresolved.id,) and f.target_index == 0 for f in result.failures)
        held = result.sets[0].n_rows
        assert held == 2 and {r[-1] for r in result.sets[0].page(0, held, columns=["county"]).rows} == {"001", "003"}

        again = engine.retry(result).result(timeout=30)
        try:
            assert again.complete and again.parent_run_id == result.run_id and again.sets[0].fragments == ()
            case = G.cases(fault=False)["incomplete"]
            assert sorted(again.sets[0].page(0, again.sets[0].n_rows).rows) == _expected_rows(case)
            # the whole partition was asked for again, every chunk: a kept
            # fragment is for inspection, never joined again
            sent = [s for s in engine.sent if s.kind == "data"]
            assert len(sent) == 2 and all(dict(s.path) == {"state": "44"} for s in sent)
            assert set(sent[1].get) & set(unresolved.columns_unresolved)
        finally:
            again.close()
    finally:
        engine.close()
        result.close()


def test_a_newer_or_older_schema_is_handled_as_stated(tmp_path, monkeypatch):
    import json
    import shutil

    from cendat.contracts import QueryFileError

    folder = tmp_path / "a"
    shutil.copytree(HERE / "complete_geometry", folder)
    manifest = folder / "manifest.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["schema"] = 8
    write_manifest(folder, document)
    with pytest.raises(QueryFileError) as info:
        load_result(folder)
    assert info.value.codes == ("file.newer_schema",)
    # an older schema is migrated by its registered function, else refused
    document["schema"] = 7
    write_manifest(folder, document)
    monkeypatch.setattr(A, "ARCHIVE_SCHEMA", 8)
    with pytest.raises(QueryFileError) as info:
        A.archive_info(folder)
    assert info.value.codes == ("file.malformed",) and "older" in str(info.value)
    seen = []

    def migrate(doc):
        seen.append(doc["schema"])
        return dict(doc, schema=doc["schema"] + 1)

    monkeypatch.setattr(A, "ARCHIVE_MIGRATIONS", {7: migrate})
    assert A.archive_info(folder).query is not None and seen == [7]


@pytest.mark.parametrize("schema", [1, 2, 3, 4, 5, 6])
@pytest.mark.parametrize("how", ["load_result", "archive_info"])
def test_a_folder_of_a_development_schema_is_refused_in_plain_words(tmp_path, how, schema):
    """Schemas 1 through 6 were written only by development versions (schema 2
    kept the carve-outs of the ledger and no listings, schema 5 one layout for
    a whole data file, schema 6 no sum of the manifest), never released:
    such a folder is refused, saying so, whatever it holds."""
    import json
    import shutil

    from cendat.contracts import QueryFileError

    folder = tmp_path / "a"
    shutil.copytree(HERE / "complete_geometry", folder)
    manifest = folder / "manifest.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["schema"] = schema
    del document["sum"]  # none of them had one
    manifest.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(QueryFileError) as info:
        (load_result if how == "load_result" else A.archive_info)(folder)
    assert info.value.codes == ("file.malformed",)
    assert "development version" in str(info.value) and "cannot read it" in str(info.value) and "run its query again" in str(info.value)
    assert not A.is_archive_folder(folder)  # nor is it replaced by a save


EARLIER = HERE / "earlier_forms"


def _kinds(result):
    return [[type(c).__name__ for c in p.segment.columns] for s in result.sets for p in s.pieces]


def _cells(result):
    out = []
    for s in result.sets:
        out.append((s.columns, s.n_rows, s.page(0, s.n_rows).rows, s.page(0, s.n_rows, typed=True).rows,
                    [(f.id, f.columns, f.page(0, f.n_rows).rows) for f in s.fragments],
                    None if s.geometry is None else sorted((f.geoid, f.geojson, f.bounds) for f in s.geometry.features())))
    return out


@pytest.mark.parametrize("name", G.NAMES)
def test_an_archive_written_before_columns_took_their_smallest_form_loads_cell_for_cell(name):
    """The archives as the store wrote them when every column of a small
    segment was a dictionary (the same format, the same version) load, and
    read the same as those it writes now: the forms differ, the cells,
    columns, fragments, boundaries and ledger do not."""
    earlier, now = load_result(EARLIER / name), load_result(HERE / name)
    try:
        assert _kinds(earlier) != _kinds(now)
        assert all(kind == "DictColumn" for kinds in _kinds(earlier) for kind in kinds)
        assert _cells(earlier) == _cells(now)
        assert earlier.coverage == now.coverage and earlier.failures == now.failures and earlier.notices == now.notices
        assert earlier.retained_bytes > now.retained_bytes  # the same rows, held smaller
    finally:
        earlier.close()
        now.close()
