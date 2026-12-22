import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from cendat.testing import TEST_KEY, county_case

from cendat_gui.store.guard import NO_KEYS
from cendat_gui.store.jsonfile import StoreError
from cendat_gui.store.library import Library

from .test_store_support import Crash, FaultOps, hidden, key_guard, make_result


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def __call__(self):
        self.now += timedelta(minutes=1)
        return self.now


def _query(state="10"):
    return county_case({state: ["001"]}).query


@pytest.fixture
def result():
    made, engine = make_result()
    yield made
    made.close()
    engine.close()


def test_save_query_only_and_with_results_inside_and_outside(tmp_path, result):
    lib = Library(tmp_path / "library", NO_KEYS, now=Clock())
    plain = lib.save("Only the query", _query(), recipe={"r": 1})
    inside = lib.save("With results", result.query, result=result)
    outside = lib.save("Results elsewhere", result.query, result=result, results_folder=tmp_path / "elsewhere")
    items = {i.id: i for i in lib.items()}
    assert not lib.rebuilt
    assert [i.id for i in lib.items()] == [outside.id, inside.id, plain.id]  # newest first
    assert items[plain.id].results == "none" and not items[plain.id].results_present
    assert items[inside.id].results == "inside" and items[inside.id].results_present
    assert items[outside.id].results == "outside" and items[outside.id].results_present
    assert items[outside.id].results_path == os.path.abspath(tmp_path / "elsewhere")
    assert items[inside.id].size_bytes > items[plain.id].size_bytes > 0
    assert items[outside.id].size_bytes > items[plain.id].size_bytes
    doc = lib.open_query(plain.id)
    assert doc.query == _query() and doc.recipe == {"r": 1}
    assert lib.read_item(plain.id).opened_at is not None
    assert lib.results_path(inside.id) == lib.folder(inside.id) / "result"
    assert lib.results_path(plain.id) is None
    assert hidden(tmp_path / "library") == [] and hidden(tmp_path / "library" / "items") == []


def test_the_library_holds_only_what_was_saved(tmp_path, result):
    lib = Library(tmp_path / "library", NO_KEYS)
    lib.save("q", _query())
    folders = [p for p in (tmp_path / "library" / "items").iterdir()]
    assert len(folders) == 1
    assert sorted(p.name for p in folders[0].iterdir()) == ["item.json", "query.cendat.json"]


def test_the_index_is_rebuilt_when_missing_wrong_or_damaged(tmp_path):
    lib = Library(tmp_path / "library", NO_KEYS, now=Clock())
    saved = [lib.save(f"item {i}", _query()) for i in range(3)]
    expected = [i.id for i in reversed(saved)]
    index = tmp_path / "library" / "index.json"
    for damage in (
        lambda: index.unlink(),
        lambda: index.write_bytes(b"{"),
        lambda: index.write_text(json.dumps({"schema": 9, "items": []})),
        lambda: index.write_text(json.dumps({"schema": 1, "items": []})),  # wrong: lists none
        lambda: index.write_text(json.dumps({"schema": 1, "items": [{"id": "x"}]})),
    ):
        damage()
        assert [i.id for i in lib.items()] == expected
        assert lib.rebuilt
        assert [i.id for i in lib.items()] == expected and not lib.rebuilt  # written back
    # a folder added by hand (copied from another machine) is picked up
    other = Library(tmp_path / "other", NO_KEYS).save("copied", _query())
    os.rename(tmp_path / "other" / "items" / other.id, tmp_path / "library" / "items" / other.id)
    assert other.id in [i.id for i in lib.items()] and lib.rebuilt


def test_an_unreadable_item_folder_is_left_out_not_fatal(tmp_path):
    lib = Library(tmp_path / "library", NO_KEYS)
    good = lib.save("good", _query())
    bad = lib.save("bad", _query())
    (lib.folder(bad.id) / "item.json").write_text(json.dumps({"schema": 1, "id": bad.id}))
    (tmp_path / "library" / "index.json").unlink()
    assert [i.id for i in lib.items()] == [good.id]
    assert lib.folder(bad.id).is_dir()


@pytest.mark.parametrize(
    "change",
    [
        {"schema": 4},
        {"results": "maybe"},
        {"results": "outside", "results_path": "relative"},
        {"saved_at": "not a date"},
        {"name": "n" * 201},
        {"id": "0" * 16},
    ],
)
def test_damaged_item_files_are_refused(tmp_path, change):
    lib = Library(tmp_path / "library", NO_KEYS)
    item = lib.save("x", _query())
    path = lib.folder(item.id) / "item.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**document, **change}), encoding="utf-8")
    with pytest.raises(StoreError):
        lib.read_item(item.id)


def test_delete_results_keeps_the_query_and_delete_removes_the_item(tmp_path, result):
    lib = Library(tmp_path / "library", NO_KEYS)
    inside = lib.save("inside", result.query, result=result)
    outside = lib.save("outside", result.query, result=result, results_folder=tmp_path / "elsewhere")
    lib.delete_results(inside.id)
    lib.delete_results(outside.id)
    assert not (lib.folder(inside.id) / "result").exists()
    assert (tmp_path / "elsewhere").is_dir()  # the user's own folder is forgotten, not deleted
    assert all(i.results == "none" and not i.results_present for i in lib.items())
    lib.delete(inside.id)
    assert [i.id for i in lib.items()] == [outside.id] and not lib.rebuilt
    assert hidden(tmp_path / "library" / "items") == []


def test_clean_up_lists_items_not_opened_for_long(tmp_path):
    clock = Clock()
    lib = Library(tmp_path / "library", NO_KEYS, now=clock)
    old = lib.save("old", _query())
    opened = lib.save("opened", _query())
    clock.now += timedelta(days=100)
    lib.touch(opened.id)
    clock.now += timedelta(days=1)
    assert [i.id for i in lib.not_opened_since(30)] == [old.id]


def test_a_crash_at_each_step_of_saving_an_item(tmp_path, result):
    count = FaultOps()
    Library(tmp_path / "count", NO_KEYS, ops=count).save("x", result.query, result=result)
    steps = len(count.calls)
    assert steps > 10
    for k in range(1, steps + 1):
        root = tmp_path / str(k) / "library"
        clock = Clock()
        lib = Library(root, NO_KEYS, now=clock)
        first = lib.save("first", _query())
        ops = FaultOps(fail_at=k, mode="crash")
        with pytest.raises(Crash):
            Library(root, NO_KEYS, ops=ops, now=clock).save("second", result.query, result=result)
        ops.die()
        lib.recover()
        items = lib.items()
        names = [i.name for i in items]
        assert names in (["first"], ["second", "first"]), (k, names)
        assert first.id in [i.id for i in items]
        for item in items:
            if item.name == "second":
                assert item.results_present
        assert hidden(root) == [] and hidden(root / "items") == [], k


def test_a_full_disk_at_each_step_of_saving_an_item(tmp_path, result):
    count = FaultOps()
    Library(tmp_path / "count", NO_KEYS, ops=count).save("x", result.query, result=result)
    for k in range(1, len(count.calls) + 1):
        root = tmp_path / str(k) / "library"
        lib = Library(root, NO_KEYS)
        lib.save("first", _query())
        try:
            Library(root, NO_KEYS, ops=FaultOps(fail_at=k)).save("second", result.query, result=result)
        except StoreError as exc:
            assert "disk is full" in exc.message or "could not be" in exc.message
        names = sorted(i.name for i in lib.items())
        assert names in (["first"], ["first", "second"]), (k, names)
        lib.recover()
        assert hidden(root / "items") == [], k


def test_the_key_is_refused_in_a_library_name_and_recipe(tmp_path, result):
    guard, _ = key_guard()
    lib = Library(tmp_path / "library", guard)
    with pytest.raises(StoreError) as info:
        lib.save(f"my {TEST_KEY}", _query())
    assert info.value.code == "key"
    with pytest.raises(StoreError):
        lib.save("fine", _query(), recipe={"note": TEST_KEY.upper()})
    with pytest.raises(StoreError):
        lib.save("fine", result.query, recipe={"note": TEST_KEY}, result=result)
    item = lib.save("fine", _query())
    with pytest.raises(StoreError):
        lib.rename(item.id, TEST_KEY)
    assert [i.name for i in lib.items()] == ["fine"]
    for here, _dirs, files in os.walk(tmp_path):
        for name in files:
            with open(os.path.join(here, name), "rb") as f:
                assert TEST_KEY.encode() not in f.read().lower()


def test_a_fault_at_each_step_after_the_outside_folder_leaves_no_trace(tmp_path, result):
    count = FaultOps()
    (tmp_path / "count").mkdir()
    Library(tmp_path / "count" / "library", NO_KEYS, ops=count).save(
        "x", result.query, result=result, results_folder=tmp_path / "count" / "out")
    steps = len(count.calls)
    assert steps > 10
    for k in range(1, steps + 1):
        base = tmp_path / str(k)
        lib = Library(base / "library", NO_KEYS)
        lib.save("first", _query())
        outside = base / "elsewhere" / "results"
        outside.parent.mkdir()
        try:
            item = Library(base / "library", NO_KEYS, ops=FaultOps(fail_at=k)).save(
                "second", result.query, result=result, results_folder=outside)
        except StoreError:
            item = None
        names = sorted(i.name for i in lib.items())
        if item is None:
            assert names == ["first"], k
            assert os.listdir(outside.parent) == [], k  # no folder, no stray
        else:  # only a step after the item was in place failed: it is saved
            assert names == ["first", "second"] and outside.is_dir(), k
        lib.recover()
        assert hidden(base / "library" / "items") == [], k


def test_an_outside_folder_that_existed_before_is_never_removed(tmp_path, result):
    outside = tmp_path / "mine"
    outside.mkdir()
    (outside / "notes.txt").write_bytes(b"the user's")
    lib = Library(tmp_path / "library", NO_KEYS)
    with pytest.raises(StoreError):
        lib.save("x", result.query, result=result, results_folder=outside)
    assert (outside / "notes.txt").read_bytes() == b"the user's"
    assert lib.items() == []


def test_open_library_follows_the_setting(tmp_path):
    from cendat_gui.store.library import open_library
    from cendat_gui.store.settings import Settings

    lib = open_library(Settings(), tmp_path / "data", NO_KEYS)
    assert lib.root == tmp_path / "data" / "library" and (lib.root / "items").is_dir()
    chosen = (tmp_path / "chosen" / "lib").absolute()
    lib = open_library(Settings(library_location=str(chosen)), tmp_path / "data", NO_KEYS)
    assert lib.root == chosen and chosen.is_dir()
    lib.save("q", _query())
    assert [i.name for i in open_library(Settings(library_location=str(chosen)), tmp_path, NO_KEYS).items()] == ["q"]


def test_open_library_refuses_a_location_it_cannot_use(tmp_path):
    from types import SimpleNamespace

    from cendat_gui.store.library import open_library

    with pytest.raises(StoreError) as info:
        open_library(SimpleNamespace(library_location="relative/lib"), tmp_path, NO_KEYS)
    assert "not a full path" in info.value.message and "Settings" in info.value.message
    blocker = tmp_path / "a-file"
    blocker.write_bytes(b"x")
    with pytest.raises(StoreError) as info:
        open_library(SimpleNamespace(library_location=str((blocker / "lib").absolute())), tmp_path, NO_KEYS)
    assert "could not be created" in info.value.message and "Settings" in info.value.message
