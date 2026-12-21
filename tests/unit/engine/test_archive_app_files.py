"""A reserved place for a front end's own files: an ``app`` member in a query
file, and an ``app/`` folder in a saved result. The library keeps them
exactly, checks them like its own files, and never interprets them."""

import json
import os

import pytest

from cendat.contracts import QueryError, QueryFileError, load_query, save_query
from cendat.engine import archive_info, load_result
from cendat.engine import archive as A
from cendat.engine.archive import read_app_files, save_result
from cendat.testing import ReferenceEngine, Scenario, county_case

from .fixtures.archives.editing import rehash

RECIPE = {"name": "Delaware counties", "steps": [1, 2.5, None, True, "x"], "nested": {"k": ["é", {}]}}


@pytest.fixture
def result(key):
    case = county_case({"10": ["001", "003"]})
    e = ReferenceEngine(Scenario(case), key)
    r = e.start(case.query).result(timeout=10)
    yield r
    r.close()
    e.close()


# --------------------------------------------------------------------------
# The app member of a query file
# --------------------------------------------------------------------------


def test_a_query_file_keeps_the_app_member_exactly(result, tmp_path):
    q = result.query
    save_query(q, tmp_path / "q.json", app=RECIPE)
    assert json.loads((tmp_path / "q.json").read_text(encoding="utf-8"))["app"] == RECIPE
    got, app = load_query(tmp_path / "q.json", with_app=True)
    assert got == q and app == RECIPE
    assert load_query(tmp_path / "q.json") == q  # the default is unchanged: the query alone
    save_query(q, tmp_path / "plain.json")
    assert load_query(tmp_path / "plain.json", with_app=True) == (q, None)
    assert "app" not in json.loads((tmp_path / "plain.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("app", [[1], "x", {"t": (1, 2)}, {1: "a"}, {"f": float("nan")}, {"o": object()}])
def test_an_app_member_is_a_json_object_that_reads_back_as_given(result, tmp_path, app):
    with pytest.raises(QueryError) as info:
        save_query(result.query, tmp_path / "q.json", app=app)
    assert info.value.codes == ("query.bad_value",)
    assert not (tmp_path / "q.json").exists()


def test_an_app_member_is_bounded(result, tmp_path):
    with pytest.raises(QueryError) as info:
        save_query(result.query, tmp_path / "q.json", app={"x": "a" * (64 * 1024)})
    assert info.value.codes == ("query.too_large",)
    fits = {"x": "a" * (64 * 1024 - 10)}
    save_query(result.query, tmp_path / "q.json", app=fits)
    assert load_query(tmp_path / "q.json", with_app=True)[1] == fits
    # a file whose app member is larger, or not an object, is refused
    document = json.loads((tmp_path / "q.json").read_text(encoding="utf-8"))
    for bad, code in (({"x": "a" * (64 * 1024)}, "query.too_large"), ([1, 2], "file.malformed")):
        document["app"] = bad
        (tmp_path / "bad.json").write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(QueryFileError) as info:
            load_query(tmp_path / "bad.json", with_app=True)
        assert info.value.codes == (code,)


# --------------------------------------------------------------------------
# The app folder of a saved result
# --------------------------------------------------------------------------


FILES = {"recipe.json": json.dumps(RECIPE).encode(), "query.cendat.json": b"{}", "empty": b""}


def test_app_files_are_saved_listed_checked_and_read_back(result, tmp_path):
    info = result.save(tmp_path / "a", app_files=FILES)
    assert info.app_files == (("recipe.json", len(FILES["recipe.json"])), ("query.cendat.json", 2), ("empty", 0))
    assert info.inventory_matches
    assert sorted(os.listdir(tmp_path / "a" / "app")) == sorted(FILES)
    listed = {f["path"] for f in json.loads((tmp_path / "a" / "manifest.json").read_text(encoding="utf-8"))["files"]}
    assert {f"app/{n}" for n in FILES} <= listed
    assert read_app_files(tmp_path / "a") == FILES
    with load_result(tmp_path / "a") as loaded:
        assert loaded.run_id == result.run_id
    assert A.is_archive_folder(tmp_path / "a")


def test_a_result_without_app_files_has_no_app_folder(result, tmp_path):
    info = result.save(tmp_path / "a")
    assert info.app_files == () and not (tmp_path / "a" / "app").exists() and read_app_files(tmp_path / "a") == {}


def test_overwrite_removes_the_old_app_files(result, tmp_path):
    result.save(tmp_path / "a", app_files=FILES)
    info = result.save(tmp_path / "a", overwrite=True, app_files={"recipe.json": b"[]"})
    assert info.app_files == (("recipe.json", 2),) and os.listdir(tmp_path / "a" / "app") == ["recipe.json"]
    result.save(tmp_path / "a", overwrite=True)
    assert not (tmp_path / "a" / "app").exists() and sorted(os.listdir(tmp_path)) == ["a"]


def test_an_unlisted_file_under_app_makes_the_folder_not_a_saved_result(result, tmp_path):
    result.save(tmp_path / "a", app_files=FILES)
    (tmp_path / "a" / "app" / "stray.txt").write_bytes(b"x")
    assert not A.is_archive_folder(tmp_path / "a")
    with pytest.raises(QueryFileError) as info:
        result.save(tmp_path / "a", overwrite=True)
    assert info.value.codes == ("file.exists",) and (tmp_path / "a" / "app" / "stray.txt").exists()
    assert archive_info(tmp_path / "a").unlisted_files == ("app/stray.txt",)
    os.remove(tmp_path / "a" / "app" / "stray.txt")
    os.mkdir(tmp_path / "a" / "app" / "sub")
    assert not A.is_archive_folder(tmp_path / "a")


def test_a_damaged_app_file_is_damage(result, tmp_path):
    result.save(tmp_path / "a", app_files=FILES)
    (tmp_path / "a" / "app" / "recipe.json").write_bytes(b"{}")
    for read in (load_result, read_app_files):
        with pytest.raises(QueryFileError) as info:
            read(tmp_path / "a")
        assert info.value.codes == ("file.damaged",)


@pytest.mark.parametrize("name", [".hidden", "", "a/b", "a\\b", "é.json", "x" * 65, "CON", "nul.txt", "end.", "a b", 7])
def test_app_file_names_follow_a_plain_grammar(result, tmp_path, name):
    with pytest.raises(QueryError) as info:
        result.save(tmp_path / "a", app_files={name: b"x"})
    assert info.value.codes == ("query.bad_value",) and not (tmp_path / "a").exists()


def test_app_files_are_bounded_and_bytes(result, tmp_path):
    for files, code in (({f"f{k}": b"" for k in range(17)}, "query.too_large"), ({"a": b"x" * (1024 * 1024 + 1)}, "query.too_large"),
                        ({"a": "text"}, "query.bad_value"), ({"A.json": b"", "a.json": b""}, "query.bad_value"),
                        (["a"], "query.bad_value")):
        with pytest.raises(QueryError) as info:
            save_result(result, tmp_path / "a", app_files=files)
        assert info.value.codes == (code,)
    assert not (tmp_path / "a").exists()
    save_result(result, tmp_path / "a", app_files={f"f{k}": b"" for k in range(16)})


def test_a_folder_whose_inventory_lists_a_bad_app_name_is_refused(result, tmp_path):
    result.save(tmp_path / "a", app_files={"ok.json": b"{}"})
    os.rename(tmp_path / "a" / "app" / "ok.json", tmp_path / "a" / "app" / "CON.json")
    manifest = json.loads((tmp_path / "a" / "manifest.json").read_text(encoding="utf-8"))
    entry = next(f for f in manifest["files"] if f["path"] == "app/ok.json")
    entry["path"] = "app/CON.json"
    rehash(tmp_path / "a", manifest)
    (tmp_path / "a" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(QueryFileError) as info:
        load_result(tmp_path / "a")
    assert info.value.codes == ("file.malformed",)


def test_the_largest_query_with_the_largest_app_member_reads_back(result, tmp_path, monkeypatch):
    """The reader's limit is exactly what the writer can produce: a query
    at its own size limit (the limit is lowered to this query's compact
    size) with an ``app`` member of exactly 64 KiB is written (compactly)
    and read back equal; one byte more of ``app`` is refused by the
    writer, and one byte more of file by the reader."""
    from cendat.contracts import query as Q
    from cendat.contracts import queryfile as QF

    q = result.query
    size = len(json.dumps(q.to_json(), separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    monkeypatch.setattr(Q, "MAX_JSON_BYTES", size)
    monkeypatch.setattr(QF, "MAX_JSON_BYTES", size)
    overhead = len(json.dumps({"x": ""}, separators=(",", ":")))
    app = {"x": "a" * (QF.MAX_APP_BYTES - overhead)}
    assert len(json.dumps(app, separators=(",", ":")).encode()) == QF.MAX_APP_BYTES
    save_query(q, tmp_path / "q.json", app=app)
    written = (tmp_path / "q.json").read_bytes()
    assert len(written) == QF._file_limit() == size + QF.APP_ALLOWANCE  # compact, and exactly the limit
    assert load_query(tmp_path / "q.json", with_app=True) == (q, app)
    with pytest.raises(QueryError) as info:
        save_query(q, tmp_path / "r.json", app={"x": app["x"] + "a"})
    assert info.value.codes == ("query.too_large",)
    (tmp_path / "big.json").write_bytes(written + b" ")
    with pytest.raises(QueryFileError) as info:
        load_query(tmp_path / "big.json", with_app=True)
    assert info.value.codes == ("query.too_large",)
