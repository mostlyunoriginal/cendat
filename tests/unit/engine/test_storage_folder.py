"""Where the volumes are: a folder of the user's own, one in it for each
process, made at the first write, gone with the process, and cleared by the next
one if it was not."""

import contextlib
import errno
import gc
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cendat.engine import storage as T
from cendat.engine.fileops import THIS_SYSTEM
from cendat.engine.storage import RowStorage, StorageFailed, default_folder

from .storage_kit import SYSTEMS, WAIT, AsWindows, Watched, cells_of, columns_of, expect, read, system

WINDOWS = os.name == "nt"
CHILD = Path(__file__).with_name("storage_child.py")


@pytest.fixture(params=SYSTEMS)
def ops(request):
    with system(request.param) as ops:
        yield ops


def names(folder):
    return sorted(p.name for p in folder.iterdir())


def next_start(ops, root, own=""):
    """On Windows a folder that another start was just looking at cannot be
    removed, and is left, empty, to the next: here it is, there only."""
    if WINDOWS or isinstance(ops._ops, AsWindows):
        T._sweep(ops, root, own)


def write(storage, k=1):
    with storage.lend() as loan:
        block = loan.write(columns_of(k), 200)
        loan.commit()
    return block


# --------------------------------------------------------------------------
# Which folder
# --------------------------------------------------------------------------


def test_the_folder_is_the_users_cache_of_each_system(monkeypatch, tmp_path):
    for name in ("XDG_CACHE_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(T.Path, "home", classmethod(lambda cls: tmp_path))
    assert default_folder("linux") == tmp_path / ".cache" / "cendat" / "rows"
    assert default_folder("darwin") == tmp_path / "Library" / "Caches" / "cendat" / "rows"
    assert default_folder("win32") == tmp_path / "AppData" / "Local" / "cendat" / "rows"
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert default_folder("linux") == tmp_path / "elsewhere" / "cendat" / "rows"
    assert default_folder("darwin") == tmp_path / "Library" / "Caches" / "cendat" / "rows"
    assert default_folder("win32") == tmp_path / "local" / "cendat" / "rows"
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/is/ignored")
    assert default_folder("linux") == tmp_path / ".cache" / "cendat" / "rows"
    monkeypatch.setattr(T, "default_folder", lambda: tmp_path / "chosen")
    assert RowStorage().root == tmp_path / "chosen"


def test_nothing_is_made_before_the_first_write(ops, tmp_path):
    root = tmp_path / "new" / "rows"
    with RowStorage(root, ops=ops) as storage:
        storage.acquire()
        loan = storage.lend()
        assert storage.folder is None and list(tmp_path.iterdir()) == []
        loan.write(columns_of(1), 200)
        assert storage.folder.parent == root and names(root) == [storage.folder.name]
        assert "lock" in names(storage.folder)
        loan.give_back()
        storage.release()
        assert storage.closed and names(root) == []


@pytest.mark.skipif(WINDOWS, reason="file modes say nothing on Windows")
def test_folder_and_files_are_their_owners_alone(ops, tmp_path):
    before = os.umask(0)  # the most open a user's settings can be
    try:
        with RowStorage(tmp_path / "rows", ops=ops) as storage, storage.lend() as loan:
            loan.write(columns_of(1), 200)
            (volume,) = storage._volumes
            assert os.stat(storage.folder).st_mode & 0o777 == 0o700
            assert os.fstat(volume.source._fd).st_mode & 0o777 == 0o600
            assert os.stat(storage.folder / "lock").st_mode & 0o777 == 0o600
    finally:
        os.umask(before)


@pytest.mark.skipif(WINDOWS, reason="file modes say nothing on Windows")
@pytest.mark.parametrize("what", ["folder", "file"])
def test_a_place_that_others_can_read_is_refused(tmp_path, monkeypatch, what):
    """Where the system says it gave other rights than were asked for."""
    class Open(type(THIS_SYSTEM)):
        def make_folder(self, path):
            super().make_folder(path)
            if what == "folder":
                os.chmod(path, 0o755)

        def make_volume(self, path):
            fd, after = super().make_volume(path)
            if what == "file":
                os.fchmod(fd, 0o644)
            return fd, after

    with RowStorage(tmp_path / "rows", ops=Open()) as storage, storage.lend() as loan:
        with pytest.raises(StorageFailed, match="kept to you alone") as info:
            loan.write(columns_of(1), 200)
        assert info.value.codes == ("engine.temporary_storage",) and storage.open_files == 0
        for words in ("The folder that was chosen", "other users of this computer", "keeps file permissions", "leave the setting out"):
            assert words in str(info.value)
        assert tmp_path.name not in repr(info.value.issues)
    assert names(tmp_path / "rows") == []
    monkeypatch.setattr(T, "default_folder", lambda: tmp_path / "rows")
    with RowStorage(ops=Open()) as storage, storage.lend() as loan:
        with pytest.raises(StorageFailed, match="Your cache folder.*Choose a folder on a disk that keeps") as info:
            loan.write(columns_of(1), 200)
        assert "setting out" not in str(info.value)  # there is none


@pytest.mark.skipif(WINDOWS, reason="there are no other modes to give there")
def test_a_system_whose_modes_say_nothing_is_not_asked_for_them(tmp_path):
    """On Windows a folder has the rights of the one it is in, and its mode
    is the same whoever may read it."""
    class Open(AsWindows):
        def make_folder(self, path):
            super().make_folder(path)
            os.chmod(path, 0o777)

    with RowStorage(tmp_path / "rows", ops=Open()) as storage:
        write(storage)
        assert storage.open_files == 1


@pytest.mark.skipif(WINDOWS, reason="a volume has its name until it is closed there")
def test_a_volume_has_no_name_where_that_is_possible(tmp_path):
    with RowStorage(tmp_path / "rows") as storage:
        write(storage)
        assert names(storage.folder) == ["lock"] and storage.open_files == 1


# --------------------------------------------------------------------------
# What others left
# --------------------------------------------------------------------------


def leave(root, name, *files, lock=True):
    folder = root / name
    folder.mkdir(parents=True)
    for f in (*files, *(["lock"] if lock else [])):
        (folder / f).write_bytes(b"left behind")
    return folder


def test_a_start_clears_what_a_dead_process_left_and_nothing_else(ops, tmp_path):
    root = tmp_path / "rows"
    dead = leave(root, "p-00000000000000aa", "v-0001", "v-0002")
    unlocked = leave(root, "p-00000000000000bb", lock=False)
    not_ours = leave(root, "photos", "holiday.jpg")
    ours_and_more = leave(root, "p-00000000000000cc", "v-0001", "notes.txt")
    (root / "p-00000000000000dd").write_bytes(b"a file with such a name")
    alive = leave(root, "p-00000000000000ee", "v-0001")
    fd = THIS_SYSTEM.open_lock(alive / "lock", new=False)
    assert THIS_SYSTEM.try_lock(fd)
    try:
        with RowStorage(root, ops=ops) as storage:
            block = write(storage)
            assert not dead.exists() and not unlocked.exists()
            assert names(not_ours) == ["holiday.jpg", "lock"] and (root / "p-00000000000000dd").is_file()
            assert "notes.txt" in names(ours_and_more) and "v-0001" not in names(ours_and_more)
            assert names(alive) == ["lock", "v-0001"]
            assert read(block) == cells_of(1)
    finally:
        THIS_SYSTEM.close(fd)
    assert "p-00000000000000ee" in names(root)


@pytest.mark.skipif(WINDOWS, reason="making a link needs a right there")
def test_a_link_is_not_followed(tmp_path):
    root, outside = tmp_path / "rows", leave(tmp_path, "outside", "v-0001")
    root.mkdir()
    (root / "p-00000000000000aa").symlink_to(outside, target_is_directory=True)
    folder = leave(root, "p-00000000000000bb", lock=False)
    (folder / "lock").symlink_to(outside / "lock")
    with RowStorage(root) as storage:
        write(storage)
        assert names(outside) == ["lock", "v-0001"] and (folder / "lock").is_symlink()


def test_a_lock_that_cannot_be_tested_counts_as_held(ops, tmp_path, monkeypatch):
    """Some network folders have none."""
    root = tmp_path / "rows"
    maybe = leave(root, "p-00000000000000aa", "v-0001")
    monkeypatch.setattr(ops._ops, "try_lock", lambda fd: None, raising=False)
    with RowStorage(root, ops=ops) as storage:
        assert read(write(storage)) == cells_of(1)
        assert names(maybe) == ["lock", "v-0001"]


def test_a_folder_that_goes_the_moment_it_is_made_is_made_again(ops, tmp_path, monkeypatch):
    """The same, before its mode was looked at."""
    root, taken, real = tmp_path / "rows", [], ops._ops.make_folder

    def make_folder(path):
        real(path)
        if not taken:
            taken.append(Path(path).name)
            os.rmdir(path)

    monkeypatch.setattr(ops._ops, "make_folder", make_folder, raising=False)
    with RowStorage(root, ops=ops) as storage:
        assert read(write(storage)) == cells_of(1)
        assert taken and names(root) == [storage.folder.name] != taken


def test_a_folder_taken_for_a_dead_one_as_it_is_made_is_made_again(ops, tmp_path, monkeypatch):
    """Another process's start may come between the making of the folder and
    the locking of it: the folder is gone, and another is made."""
    root, taken = tmp_path / "rows", []
    real = ops._ops.open_lock

    def open_lock(path, *, new):
        if new and not taken:
            taken.append(Path(path).parent.name)
            os.rmdir(Path(path).parent)
        return real(path, new=new)

    monkeypatch.setattr(ops._ops, "open_lock", open_lock, raising=False)
    with RowStorage(root, ops=ops) as storage:
        assert read(write(storage)) == cells_of(1)
        assert taken and names(root) == [storage.folder.name] != taken


def test_a_dead_folders_lock_is_not_let_go_of_before_it_is_gone(tmp_path, monkeypatch):
    """Where an open file can be removed. Otherwise its maker, which has only
    now come to locking it, would lock what is removed the next moment."""
    if WINDOWS:
        pytest.skip("an open file cannot be removed: there the maker's having it open is what keeps it")
    root, there = tmp_path / "rows", []
    leave(root, "p-00000000000000aa")
    ops = Watched(THIS_SYSTEM)
    lock = root / "p-00000000000000aa" / "lock"

    def close(fd):
        there.append(lock.exists())
        THIS_SYSTEM.close(fd)

    monkeypatch.setattr(ops, "close", close, raising=False)
    T._sweep(ops, root, "")
    assert there == [False] and not lock.parent.exists()


@pytest.mark.parametrize("ops", ["this system", "as Windows"], indirect=True)
@pytest.mark.parametrize("when", ["before the lock is removed", "after it is removed", "when the folder is gone", "first"])
def test_a_maker_and_a_start_that_meet_at_the_lock(ops, tmp_path, monkeypatch, when):
    """One process has made its folder and is about to lock it; another starts
    and takes it for a dead one's. Whoever comes first, the maker ends up with a
    folder that is there and that it alone has locked."""
    root = tmp_path / "rows"
    made, here, go = threading.Event(), threading.Event(), threading.Event()
    inner = ops._ops
    try_lock, remove, places, wrong = inner.try_lock, inner.remove, [], []
    first = threading.local()

    def lock_of_the_maker(fd):
        if getattr(first, "maker", False):
            first.maker = False
            if when == "first":
                got = try_lock(fd)
                made.set()
                assert here.wait(WAIT)
                return got
            made.set()  # its lock is there, open and not locked
            assert here.wait(WAIT)
            got = try_lock(fd)
            go.set()
            return got
        return try_lock(fd)

    def remove_of_the_other(path):
        if threading.current_thread() is other and Path(path).name == "lock" and not here.is_set():
            if when == "before the lock is removed":
                here.set()
                assert go.wait(WAIT)
            elif when == "after it is removed":
                try:
                    remove(path)
                finally:
                    here.set()
                    assert go.wait(WAIT)
                return
        remove(path)

    def make():
        first.maker = True
        try:
            places.append(T._make_place(ops, root))
        except BaseException as exc:  # noqa: BLE001 - looked at below
            wrong.append(exc)

    def start():
        try:
            assert made.wait(WAIT)
            T._sweep(ops, root, "")
        except BaseException as exc:  # noqa: BLE001 - looked at below
            wrong.append(exc)
        finally:
            here.set()

    monkeypatch.setattr(inner, "try_lock", lock_of_the_maker, raising=False)
    monkeypatch.setattr(inner, "remove", remove_of_the_other, raising=False)
    maker, other = threading.Thread(target=make, daemon=True), threading.Thread(target=start, daemon=True)
    maker.start()
    other.start()
    for t in (maker, other):
        t.join(WAIT)
    assert not wrong and len(places) == 1, wrong
    (place,) = places
    expect(names(place.path) == ["lock"], f"another start clears folders {when}", "a folder that its maker has locked stays")
    fd = inner.open_lock(place.path / "lock", new=False)
    expect(try_lock(fd) is False, "locking the lock of a live process", "it is refused")
    inner.close(fd)
    T._clear_place(place)
    T._sweep(ops, root, "")  # an empty one may be left, where the maker had it open
    assert names(root) == []


def test_a_lock_that_cannot_be_opened_leaves_no_folder(ops, tmp_path, monkeypatch):
    def open_lock(path, *, new):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(ops, "open_lock", open_lock, raising=False)
    with RowStorage(tmp_path / "rows", ops=ops) as storage:
        with pytest.raises(StorageFailed) as info:
            write(storage)
        assert info.value.codes == ("file.unavailable",) and names(tmp_path / "rows") == []


def test_starts_at_once_do_not_clear_each_other(ops, tmp_path):
    """Eight storages of folders of their own, as eight processes make."""
    root, outcomes = tmp_path / "rows", []
    barrier = threading.Barrier(8)

    def start(k):
        barrier.wait(WAIT)
        for _ in range(12):
            try:
                place = T._make_place(ops, root)
                try:
                    T._sweep(ops, root, place.path.name)
                    outcomes.append((place.path / "lock").is_file())
                finally:
                    T._clear_place(place)
            except BaseException as exc:  # noqa: BLE001 - looked at below
                outcomes.append(repr(exc))

    threads = [threading.Thread(target=start, args=(k,), daemon=True) for k in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT)
    assert outcomes == [True] * 96, [x for x in outcomes if x is not True]
    next_start(ops, root)
    assert names(root) == []


def test_two_first_writes_at_once_share_one_folder(ops, tmp_path, monkeypatch):
    """Of one storage, or of two: each has made one, and one is used."""
    root = tmp_path / "rows"
    for storages in (1, 2):
        real, both = T._make_place, threading.Barrier(2)

        def make(*args, real=real, both=both):
            place = real(*args)
            both.wait(WAIT)
            return place

        used = [RowStorage(root, ops=ops) for _ in range(storages)] * (3 - storages)
        blocks = []
        with monkeypatch.context() as patch:
            patch.setattr(T, "_make_place", make)
            threads = [threading.Thread(target=lambda s=s: blocks.append(write(s)), daemon=True) for s in used]
            for t in threads:
                t.start()
            for t in threads:
                t.join(WAIT)
        assert [read(b) for b in blocks] == [cells_of(1)] * 2
        next_start(ops, root, used[0].folder.name)
        assert names(root) == [used[0].folder.name] == [used[1].folder.name]
        used[0].close()
        assert len(names(root)) == storages - 1
        used[1].close()
        assert names(root) == []


def test_the_end_of_the_process_clears_what_is_open_still(ops, tmp_path, monkeypatch):
    """Storages that were dropped, and those in use."""
    monkeypatch.setattr(T, "_places", {})
    one, two = RowStorage(tmp_path / "one", ops=ops), RowStorage(tmp_path / "two", ops=ops)
    write(one), write(two)
    del one
    gc.collect()
    T._at_exit()
    assert names(tmp_path / "one") == []
    if not WINDOWS and not isinstance(ops._ops, AsWindows):  # there a volume that is open keeps its folder
        assert names(tmp_path / "two") == []
    two.close()
    with RowStorage(tmp_path / "two", ops=ops) as again:
        write(again)
        assert names(tmp_path / "two") == [again.folder.name]


def test_what_a_forked_child_does_first(tmp_path, monkeypatch):
    """As the child does it, looked at in this process: its parent's locks are
    closed, so that they end with the parent, and nothing else is touched."""
    place = T._make_place(THIS_SYSTEM, tmp_path / "rows")
    monkeypatch.setattr(T, "_places", {place.key: place})
    monkeypatch.setattr(T, "_places_lock", T._places_lock)
    fd = place.fd
    T._in_a_forked_child()
    with pytest.raises(OSError):
        os.fstat(fd)
    assert place.fd < 0 and not T._places and names(place.path) == ["lock"]
    T._clear_place(place)  # it is not this process's to clear any more
    assert names(place.path) == ["lock"]
    T._sweep(THIS_SYSTEM, tmp_path / "rows", "")
    assert names(tmp_path / "rows") == []


def test_a_storage_of_another_process_makes_no_file_there(ops, tmp_path):
    with RowStorage(tmp_path / "rows", ops=ops) as storage, storage.lend() as loan, storage.lend() as other:
        write_to = loan.write(columns_of(1), 200)
        place = storage._place
        place.pid += 1
        try:
            with pytest.raises(StorageFailed):
                other.write(columns_of(2), 200)
        finally:
            place.pid -= 1
        assert storage.open_files == 1 and read(write_to) == cells_of(1)


# --------------------------------------------------------------------------
# Another process
# --------------------------------------------------------------------------


@contextlib.contextmanager
def child(root, mebibytes):
    """A process that holds that much in ``root``: ``(process, its folder)``;
    killed at the end if the test did not."""
    process = subprocess.Popen([sys.executable, str(CHILD), str(root), str(mebibytes)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               stdin=subprocess.DEVNULL, text=True)
    said: list = []
    try:
        listener = threading.Thread(target=lambda: said.append(process.stdout.readline().split()), daemon=True)
        listener.start()
        listener.join(60)
        if not said or said[0][:1] != ["ready"]:
            process.kill()
            pytest.fail(f"the child did not say it was ready: {process.communicate(timeout=WAIT)[1][-2000:]}")
        assert int(said[0][2]) >= mebibytes << 20
        yield process, Path(root) / said[0][1]
    finally:
        process.kill()
        process.communicate(timeout=WAIT)


def until(condition):
    end = time.monotonic() + WAIT
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.02)
    return True


def test_what_a_killed_process_held_is_free_and_its_folder_goes_at_the_next_start(tmp_path):
    root = tmp_path / "rows"
    with child(root, 50) as (dead, dead_folder), child(root, 1) as (_live, live_folder):
        with RowStorage(root) as storage:
            write(storage)
            assert dead_folder.exists() and live_folder.exists()  # both are alive
        dead.kill()
        dead.wait(timeout=WAIT)
        expect(until(lambda: names(dead_folder) == ["lock"]), f"a process with 50 MiB is killed, and {names(dead_folder)} is in its folder",
               "its volume is gone with it: it had no name, or is deleted as its handle closes")

        def cleared():
            with RowStorage(root) as again:
                write(again)
            return not dead_folder.exists()

        expect(until(cleared), "a process starts after another was killed", "it can take the dead one's lock and remove its folder")
        expect(live_folder.exists() and "lock" in names(live_folder), "a process starts beside another that lives",
               "it cannot take the other's lock and leaves its folder alone")


@pytest.mark.skipif(not hasattr(os, "posix_fallocate") or WINDOWS, reason="room on the disk is asked of a POSIX system")
def test_the_room_of_a_killed_process_is_back(tmp_path):
    def used():
        s = os.statvfs(tmp_path)
        return (s.f_blocks - s.f_bfree) * s.f_frsize

    with child(tmp_path / "rows", 200) as (process, _folder):
        with_it = used()
        process.kill()
        process.wait(timeout=WAIT)
        assert until(lambda: used() < with_it - (100 << 20)), "200 MiB of a dead process are not given back"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="there is no fork")
@pytest.mark.skipif(not getattr(sys, "_is_gil_enabled", lambda: True)(), reason="a fork beside threads is not asked of this build")
@pytest.mark.filterwarnings("ignore:This process:DeprecationWarning")
def test_a_forked_child_leaves_its_parents_storage_alone(tmp_path):
    """It can read what it was born with, writes nothing into it, makes a
    folder of its own, and its end takes nothing from its parent."""
    root = tmp_path / "rows"
    with RowStorage(root) as storage:
        block = write(storage)
        folder = storage.folder
        loan = storage.lend()
        loan.write(columns_of(2), 200)
        out, into = os.pipe()
        pid = os.fork()
        if not pid:
            said = b"?"
            try:
                assert read(block) == cells_of(1), "reading"
                try:
                    loan.write(columns_of(3), 200)
                    raise AssertionError("it wrote into its parent's volume")
                except StorageFailed:
                    pass
                try:
                    storage.lend().write(columns_of(3), 200)
                    raise AssertionError("it made a volume in its parent's folder")
                except StorageFailed:
                    pass
                with RowStorage(root) as mine:
                    assert read(write(mine, 4)) == cells_of(4) and mine.folder != folder, "its own"
                storage.close()
                T._at_exit()
                said = b"right"
            except BaseException as exc:  # noqa: BLE001 - told to the parent
                said = repr(exc).encode()[:900]
            os.write(into, said)
            os._exit(0)
        os.close(into)
        said = os.read(out, 1000)
        os.close(out)
        os.waitpid(pid, 0)
        assert said == b"right"
        assert folder.exists() and "lock" in names(folder) and read(block) == cells_of(1)
        fd = THIS_SYSTEM.open_lock(folder / "lock", new=False)
        assert THIS_SYSTEM.try_lock(fd) is False  # still the parent's
        THIS_SYSTEM.close(fd)
        block = loan.write(columns_of(5), 200)
        assert read(block) == cells_of(5)
        loan.give_back()


def test_a_process_that_ends_clears_its_folder(tmp_path):
    script = ("import sys; from pathlib import Path; from cendat.engine import store as S; from cendat.engine.storage import RowStorage\n"
              "s = RowStorage(Path(sys.argv[1])); l = s.lend(); l.write([S.TextColumn.encode(['a'])], 1); l.commit()\n"
              "print(s.folder.name)")  # nothing is closed
    done = subprocess.run([sys.executable, "-c", script, str(tmp_path / "rows")], capture_output=True, text=True, timeout=60)
    expect(done.returncode == 0 and done.stderr == "", "a process ends with its storage open", f"it ends quietly, not with: {done.stderr}")
    left = names(tmp_path / "rows")
    if WINDOWS and left:  # the volume was open until the very end: the next start clears the folder
        with RowStorage(tmp_path / "rows") as storage:
            write(storage)
        left = names(tmp_path / "rows")
    expect(left == [], f"a process has ended, and {left} is left", "its folder is removed at its exit, or by the next start on Windows")


# --------------------------------------------------------------------------
# Threads, on a build without the interpreter's lock too
# --------------------------------------------------------------------------


@pytest.mark.parametrize("limit", [0, 1 << 16])
def test_threads_write_and_read_one_storage_at_once(tmp_path, limit):
    """In a process of its own: a build without the interpreter's lock may
    end the process where the engine is wrong."""
    script = Path(__file__).with_name("storage_threads.py")
    done = subprocess.run([sys.executable, str(script), str(tmp_path / "rows"), str(limit)], capture_output=True, text=True, timeout=240)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split() == ["right"], done.stdout[-2000:]
