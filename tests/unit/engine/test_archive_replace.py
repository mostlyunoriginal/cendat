"""Replacing a saved result keeps the old one until the new one is in
place, at every step that can fail; a failure to write is the library's
error; a path that cannot name a folder is ``file.not_found``.

Faults are injected through the module's seam (``_mkdir``, ``_rename``,
``_remove``, ``_rmdir``), never by damaging a real disk."""

import json
import os

import pytest

from cendat.contracts import QueryFileError
from cendat.engine import archive_info, load_result
from cendat.engine import archive as A
from cendat.testing import ReferenceEngine, Scenario, county_case

from .fixtures.archives.editing import write_manifest


@pytest.fixture
def results(key):
    """Two results of one query with different run ids: the old and the
    new."""
    case = county_case({"10": ["001", "003"]})
    e = ReferenceEngine(Scenario(case), key)
    old = e.start(case.query).result(timeout=10)
    new = e.start(case.query).result(timeout=10)
    assert old.run_id != new.run_id
    yield old, new
    old.close()
    new.close()
    e.close()


def run_id_at(folder):
    with load_result(folder) as r:
        return r.run_id


def entries(folder):
    return sorted(os.listdir(folder))


def failing(real, when):
    """``real``, raising ``OSError`` on the calls ``when`` says (numbered
    from 1, or a predicate of the arguments)."""
    calls = []

    def call(*args, **kw):
        calls.append(args)
        if (len(calls) in when) if isinstance(when, set) else when(*args):
            raise OSError("injected")
        return real(*args, **kw)

    call.calls = calls
    return call


def test_replacing_in_order_new_written_old_aside_new_in_old_removed(results, tmp_path, monkeypatch):
    old, new = results
    old.save(tmp_path / "a")
    seen = []
    real = A._rename

    def rename(src, dst):
        staged = [n for n in os.listdir(tmp_path) if n.startswith(".a.tmp-")]
        whole = bool(staged) and (tmp_path / staged[0] / "manifest.json").is_file()
        seen.append((os.path.basename(src), os.path.basename(dst), whole))
        return real(src, dst)

    remove = failing(os.remove, lambda *a: False)
    monkeypatch.setattr(A, "_rename", rename)
    monkeypatch.setattr(A, "_remove", remove)
    new.save(tmp_path / "a", overwrite=True)
    (aside, publish) = seen
    assert aside[0] == "a" and aside[1].startswith(".a.old-") and aside[2]  # the new one was whole first
    assert publish[0].startswith(".a.tmp-") and publish[1] == "a"
    assert remove.calls and all(".a.old-" in str(c[0]) for c in remove.calls)  # only then, and only the old one's
    assert entries(tmp_path) == ["a"] and run_id_at(tmp_path / "a") == new.run_id


def test_a_staging_folder_that_cannot_be_made_is_the_librarys_error(results, tmp_path, monkeypatch):
    old, new = results
    old.save(tmp_path / "a")
    monkeypatch.setattr(A, "_mkdir", failing(os.mkdir, lambda path, *a: ".tmp-" in os.path.basename(str(path))))
    with pytest.raises(QueryFileError) as info:
        new.save(tmp_path / "a", overwrite=True)
    assert info.value.codes == ("file.damaged",) and "could not be made" in str(info.value)
    assert entries(tmp_path) == ["a"] and run_id_at(tmp_path / "a") == old.run_id
    with pytest.raises(QueryFileError):
        new.save(tmp_path / "b")
    assert entries(tmp_path) == ["a"]


def test_old_not_moved_aside_leaves_it_unchanged(results, tmp_path, monkeypatch):
    old, new = results
    old.save(tmp_path / "a")
    monkeypatch.setattr(A, "_rename", failing(os.rename, {1}))
    with pytest.raises(QueryFileError) as info:
        new.save(tmp_path / "a", overwrite=True)
    assert info.value.codes == ("file.damaged",) and "could not be moved aside" in str(info.value)
    assert entries(tmp_path) == ["a"] and run_id_at(tmp_path / "a") == old.run_id


def test_new_not_put_in_place_moves_the_old_back(results, tmp_path, monkeypatch):
    old, new = results
    old.save(tmp_path / "a")
    monkeypatch.setattr(A, "_rename", failing(os.rename, {2}))
    with pytest.raises(QueryFileError) as info:
        new.save(tmp_path / "a", overwrite=True)
    assert info.value.codes == ("file.damaged",) and "back where it was" in str(info.value)
    assert entries(tmp_path) == ["a"] and run_id_at(tmp_path / "a") == old.run_id


def test_old_not_moved_back_is_left_where_it_is_and_named(results, tmp_path, monkeypatch):
    old, new = results
    old.save(tmp_path / "a")
    rename = failing(os.rename, {2, 3})
    monkeypatch.setattr(A, "_rename", rename)
    remove = failing(os.remove, lambda *a: False)
    monkeypatch.setattr(A, "_remove", remove)
    with pytest.raises(QueryFileError) as info:
        new.save(tmp_path / "a", overwrite=True)
    aside = rename.calls[0][1]
    assert os.path.basename(aside).startswith(".a.old-")
    assert info.value.codes == ("file.damaged",) and info.value.aside == str(aside)  # the whole path
    assert os.path.basename(aside)[-13:] in str(info.value)  # ".old-" and the token, beside the path given
    assert "could not be moved back" in str(info.value) and "Nothing was deleted" in str(info.value)
    # the old result is whole where the error says; the new one's staging is gone
    assert entries(tmp_path) == [os.path.basename(aside)]
    assert run_id_at(aside) == old.run_id
    assert not any(str(aside) in str(c[0]) for c in remove.calls)  # nothing of it was deleted
    monkeypatch.undo()
    with pytest.raises(QueryFileError) as missing:
        archive_info(tmp_path / "a")  # the "not found" error points at it
    assert missing.value.codes[0] == "file.not_found" and "interrupted save" in str(missing.value)


def test_an_interruption_while_putting_the_new_in_place_moves_the_old_back(results, tmp_path, monkeypatch):
    old, new = results
    old.save(tmp_path / "a")
    real = os.rename
    calls = []

    def rename(src, dst):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(src, dst)

    monkeypatch.setattr(A, "_rename", rename)
    with pytest.raises(KeyboardInterrupt):
        new.save(tmp_path / "a", overwrite=True)
    assert entries(tmp_path) == ["a"] and run_id_at(tmp_path / "a") == old.run_id


@pytest.mark.parametrize("seam", ["_remove", "_rmdir"])
def test_old_not_removed_after_the_swap_is_a_reported_leftover(results, tmp_path, monkeypatch, seam):
    old, new = results
    old.save(tmp_path / "a")
    real = getattr(A, seam)
    monkeypatch.setattr(A, seam, failing(real, lambda path, *a: ".a.old-" in str(path)))
    info = new.save(tmp_path / "a", overwrite=True)
    assert run_id_at(tmp_path / "a") == new.run_id
    (left,) = info.leftovers
    assert os.path.basename(left).startswith(".a.old-")


@pytest.mark.parametrize("how", ["load_result", "archive_info", "save_result"])
def test_a_path_with_a_nul_character_is_not_found(results, how):
    old, _new = results
    call = {"load_result": lambda: load_result("a\x00b"), "archive_info": lambda: archive_info("a\x00b"),
            "save_result": lambda: old.save("a\x00b")}[how]
    with pytest.raises(QueryFileError) as info:
        call()
    assert info.value.codes == ("file.not_found",)


@pytest.mark.parametrize("how", ["load_result", "archive_info"])
def test_a_time_before_the_first_utc_time_is_damage(results, tmp_path, how):
    old, _new = results
    old.save(tmp_path / "a")
    path = tmp_path / "a" / "manifest.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["created_at"] = "0001-01-01T00:00:00+05:00"
    write_manifest(tmp_path / "a", document)
    with pytest.raises(QueryFileError) as info:
        (load_result if how == "load_result" else archive_info)(tmp_path / "a")
    assert info.value.codes == ("file.damaged",)
