import pytest

from cendat_gui.store import atomic
from cendat_gui.store.jsonfile import StoreError

from .test_store_support import Crash, FaultOps, hidden, tree

OLD = b"old version\n" * 10
NEW = b"new version, longer\n" * 20


def _file_steps(tmp_path):
    ops = FaultOps()
    target = tmp_path / "probe.json"
    target.write_bytes(OLD)
    atomic.write_file(target, NEW, ops=ops)
    return len(ops.calls)


def test_a_file_write_takes_these_steps(tmp_path):
    ops = FaultOps()
    target = tmp_path / "f.json"
    target.write_bytes(OLD)
    atomic.write_file(target, NEW, ops=ops)
    assert ops.calls == ["open_new", "write", "sync", "close", "replace", "sync_dir"]
    assert target.read_bytes() == NEW
    assert hidden(tmp_path) == []


@pytest.mark.parametrize("mode", ["oserror", "crash"])
def test_a_fault_at_every_step_of_a_file_write_leaves_old_or_new(tmp_path, mode):
    (tmp_path / "count").mkdir()
    steps = _file_steps(tmp_path / "count")
    assert steps == 6
    for k in range(1, steps + 1):
        folder = tmp_path / f"{mode}-{k}"
        folder.mkdir()
        target = folder / "f.json"
        target.write_bytes(OLD)
        ops = FaultOps(fail_at=k, mode=mode)
        raised = None
        try:
            atomic.write_file(target, NEW, ops=ops)
        except (StoreError, Crash) as exc:
            raised = exc
        ops.die()
        content = target.read_bytes()
        assert content in (OLD, NEW), k
        moved = k > 5  # the move is step 5; only the folder's sync follows
        assert content == (NEW if moved else OLD), k
        if mode == "oserror":
            # the code cleaned up after itself, and said so plainly
            assert hidden(folder) == [], k
            if raised is not None:
                assert isinstance(raised, StoreError) and "disk is full" in raised.message
        # the next start
        atomic.recover(target)
        assert hidden(folder) == [], k
        assert target.read_bytes() == content


def test_a_new_file_crash_before_the_move_leaves_nothing(tmp_path):
    target = tmp_path / "f.json"
    ops = FaultOps(fail_at=3, mode="crash")
    with pytest.raises(Crash):
        atomic.write_file(target, NEW, ops=ops)
    ops.die()
    assert not target.exists()
    assert len(hidden(tmp_path)) == 1
    atomic.recover(target)
    assert hidden(tmp_path) == [] and not target.exists()


def test_a_busy_file_is_tried_again_then_replaced(tmp_path):
    target = tmp_path / "f.json"
    target.write_bytes(OLD)
    ops = FaultOps(busy=2)
    atomic.write_file(target, NEW, ops=ops)
    assert target.read_bytes() == NEW
    assert ops.pauses == 2


def test_a_file_open_elsewhere_fails_plainly_and_keeps_the_old_version(tmp_path):
    target = tmp_path / "settings.json"
    target.write_bytes(OLD)
    ops = FaultOps(busy=100)
    with pytest.raises(atomic.FileBusy) as info:
        atomic.write_file(target, NEW, what="settings file", ops=ops, busy_tries=4)
    assert info.value.code == "busy"
    assert "open in another program" in info.value.message
    assert target.read_bytes() == OLD
    assert hidden(tmp_path) == []
    assert ops.pauses == 3


def test_a_permission_error_that_is_not_a_sharing_violation_is_not_retried(tmp_path):
    class Denied(FaultOps):
        def replace(self, source, target):
            self.calls.append("replace")
            raise PermissionError(13, "denied")

    target = tmp_path / "f.json"
    target.write_bytes(OLD)
    ops = Denied()
    with pytest.raises(StoreError) as info:
        atomic.write_file(target, NEW, ops=ops)
    if atomic._WINDOWS:  # there every permission error on a move is a sharing violation
        assert info.value.code == "busy"
    else:
        assert info.value.code == "write" and ops.calls.count("replace") == 1
    assert target.read_bytes() == OLD and hidden(tmp_path) == []


# ---------------------------------------------------------------- folders

OLD_TREE = {"a.txt": b"old a", "sub/b.txt": b"old b"}
NEW_TREE = {"a.txt": b"new a", "c.txt": b"new c", "sub/b.txt": b"new b"}


def _filler(ops, files):
    def fill(tmp):
        ops.mkdir(tmp)
        ops.mkdir(tmp / "sub")
        for name, data in files.items():
            atomic.write_file(tmp / name, data, ops=ops)

    return fill


def _make(folder, files):
    for name, data in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _folder_steps(tmp_path):
    root = tmp_path / "count"
    root.mkdir()
    target = root / "archive"
    _make(target, OLD_TREE)
    ops = FaultOps()
    atomic.replace_folder(target, _filler(ops, NEW_TREE), ops=ops)
    assert tree(target) == NEW_TREE and hidden(root) == []
    return len(ops.calls)


@pytest.mark.parametrize("mode", ["oserror", "crash"])
@pytest.mark.parametrize("existing", [True, False])
def test_a_fault_at_every_step_of_a_folder_replacement_leaves_old_or_new(tmp_path, mode, existing):
    steps = _folder_steps(tmp_path)
    assert steps > 20
    for k in range(1, steps + 1):
        root = tmp_path / f"{mode}-{k}"
        root.mkdir()
        target = root / "archive"
        if existing:
            _make(target, OLD_TREE)
        ops = FaultOps(fail_at=k, mode=mode)
        try:
            atomic.replace_folder(target, _filler(ops, NEW_TREE), ops=ops)
        except (StoreError, Crash):
            pass
        ops.die()
        before = tree(target) if target.exists() else None
        if mode == "oserror":
            assert before in ((OLD_TREE if existing else None), NEW_TREE), k
            leftovers = hidden(root)
            # only a set-aside old folder whose deletion failed may remain
            assert all(".old-" in n for n in leftovers), (k, leftovers)
        atomic.recover(target)
        after = tree(target) if target.exists() else None
        assert after in ((OLD_TREE if existing else None), NEW_TREE), (k, after)
        assert hidden(root) == [], k
        if before is not None:
            assert after == before, k  # recovery never goes back on what was in place


def test_recover_puts_a_complete_new_folder_in_place(tmp_path):
    target = tmp_path / "archive"
    _make(tmp_path / ".archive.new-aa", NEW_TREE)
    _make(tmp_path / ".archive.old-aa", OLD_TREE)
    _make(tmp_path / ".archive.tmp-bb", {"x": b"half"})
    _make(tmp_path / "..archive.tmp-bb.tmp-cc", {"y": b"engine's own"})
    atomic.recover(target)
    assert tree(target) == NEW_TREE
    assert hidden(tmp_path) == []


def test_recover_puts_the_old_folder_back_when_there_is_no_new_one(tmp_path):
    target = tmp_path / "archive"
    _make(tmp_path / ".archive.old-aa", OLD_TREE)
    _make(tmp_path / ".archive.tmp-aa", {"x": b"half"})
    atomic.recover(target)
    assert tree(target) == OLD_TREE and hidden(tmp_path) == []


def test_recover_leaves_unrelated_names_alone(tmp_path):
    (tmp_path / ".archive2.tmp-aa").write_bytes(b"x")
    (tmp_path / ".archive.tmp-zz").write_bytes(b"x")  # not a token this module makes
    (tmp_path / "notes.txt").write_bytes(b"x")
    atomic.recover(tmp_path / "archive")
    assert sorted(p.name for p in tmp_path.iterdir()) == [".archive.tmp-zz", ".archive2.tmp-aa", "notes.txt"]


def test_a_busy_folder_fails_plainly_and_keeps_the_old_one(tmp_path):
    target = tmp_path / "archive"
    _make(target, OLD_TREE)
    ops = FaultOps(busy=100)
    with pytest.raises(StoreError) as info:
        atomic.replace_folder(target, _filler(FaultOps(), NEW_TREE), what="tab's results", ops=ops, busy_tries=3)
    assert info.value.code == "busy" and "open in another program" in info.value.message
    assert tree(target) == OLD_TREE and hidden(tmp_path) == []


def test_an_error_from_fill_is_raised_and_nothing_is_left(tmp_path):
    target = tmp_path / "archive"
    _make(target, OLD_TREE)

    def fill(tmp):
        tmp.mkdir()
        (tmp / "x").write_bytes(b"x")
        raise ValueError("not this")

    with pytest.raises(ValueError):
        atomic.replace_folder(target, fill)
    assert tree(target) == OLD_TREE and hidden(tmp_path) == []


def test_remove_folder_is_whole_or_gone_after_a_crash(tmp_path):
    for k in (1, 2):
        root = tmp_path / str(k)
        root.mkdir()
        target = root / "item"
        _make(target, OLD_TREE)
        ops = FaultOps(fail_at=k, mode="crash")
        with pytest.raises(Crash):
            atomic.remove_folder(target, ops=ops)
        atomic.recover(target)
        assert hidden(root) == []
        # crashed before the rename: still there; after it: put back whole
        assert tree(target) == OLD_TREE


def test_read_only_files_are_removed_too(tmp_path):
    import os
    import stat

    target = tmp_path / "archive"
    _make(target, OLD_TREE)
    os.chmod(target / "a.txt", stat.S_IREAD)
    atomic.remove_folder(target)
    assert not target.exists() and hidden(tmp_path) == []
