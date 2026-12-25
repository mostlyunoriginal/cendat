"""What keeping rows on disk asks of the system it runs on, tried on that
system. Nothing of the engine's is tested here but the reading of an open file
(:class:`cendat.engine.blocks.FileSource`): each test is one assumption, made
with the calls of the standard library that rest on it, and its message says
which one does not hold.

Processes are ended the way a crash ends them (killed), and every file is made
under the test's own folder."""

import contextlib
import json
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cendat.engine import blocks as K

WINDOWS = os.name == "nt"
WAIT = 60
BINARY = getattr(os, "O_BINARY", 0)

#: What the children run too: the calls each assumption is about.
CALLS = '''
import os, sys, time

WINDOWS = os.name == "nt"


def open_private(path):
    """A new file for this process alone, gone when the process is: it loses
    its name at once, or, on Windows, is deleted when its last handle closes."""
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
    if WINDOWS:
        return os.open(path, flags | os.O_BINARY | os.O_NOINHERIT | os.O_TEMPORARY, 0o600)
    fd = os.open(path, flags | os.O_CLOEXEC, 0o600)
    os.unlink(path)
    return fd


def lock(path):
    """A handle that holds the lock of ``path``, or None: somebody has it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        if WINDOWS:
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def ready():
    print("ready", flush=True)
    time.sleep(600)
'''
calls: dict = {}
exec(compile(CALLS, "<the calls tried>", "exec"), calls)  # noqa: S102 - the same text the children run
open_private, lock = calls["open_private"], calls["lock"]


@contextlib.contextmanager
def child(script, *args):
    """A process that runs ``script`` after :data:`CALLS` until it says it is
    ready; killed at the end if the test did not."""
    process = subprocess.Popen([sys.executable, "-c", CALLS + script, *map(str, args)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               stdin=subprocess.DEVNULL, text=True)
    said: list = []
    try:
        listener = threading.Thread(target=lambda: said.append(process.stdout.readline()), daemon=True)
        listener.start()
        listener.join(WAIT)
        if [line.strip() for line in said] != ["ready"]:
            process.kill()
            listener.join(WAIT)
            why = process.communicate(timeout=WAIT)[1][-2000:]
            pytest.fail(f"the child process did not say it was ready within {WAIT} seconds, but {said}: {why}")
        yield process
    finally:
        process.kill()
        process.communicate(timeout=WAIT)


def ended(process):
    process.kill()
    process.wait(timeout=WAIT)


def until(condition):
    """Whether ``condition()`` comes true: a system may take a moment to
    clear up after a process that was killed."""
    end = time.monotonic() + WAIT
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.02)
    return True


def started(*targets):
    """A thread for each of ``targets``, started; none keeps the tests from
    ending."""
    threads = [threading.Thread(target=target, daemon=True) for target in targets]
    for thread in threads:
        thread.start()
    return threads


def all_ended(threads, what):
    """Wait for ``threads`` no longer than :data:`WAIT` in all."""
    end = time.monotonic() + WAIT
    for thread in threads:
        thread.join(max(0.0, end - time.monotonic()))
    late = sum(thread.is_alive() for thread in threads)
    assert not late, f"{late} of {len(threads)} {what} had not ended after {WAIT} seconds"


@contextlib.contextmanager
def reading(targets, stop, what):
    """``targets`` in threads of their own while the block runs; then ``stop``
    is set and they end. What went wrong in the block is what is reported,
    not that a reader is late because of it."""
    threads = started(*targets)
    try:
        yield
    except BaseException:
        stop.set()
        for thread in threads:
            thread.join(1)
        raise
    stop.set()
    all_ended(threads, what)


class Stages:
    """How a writer knows that a reader read in the middle of its work. The
    writer names a stage and waits, holding nothing, until a read that began
    in that stage was found right; a reader says at which stage each read
    began and what it came to."""

    def __init__(self):
        self.now = 0
        self.right = 0
        self.wrong: list = []
        self._read: set = set()
        self._changed = threading.Condition()

    def outcome(self, began, right):
        with self._changed:
            if right is True:
                self.right += 1
                self._read.add(began)
            else:
                self.wrong.append(right)
            self._changed.notify_all()

    def wait_for_a_read(self, what):
        with self._changed:
            self.now += 1
            stage = self.now
            self._changed.wait_for(lambda: stage in self._read or self.wrong, WAIT)
            assert not self.wrong, f"{what}: {self.wrong[:3]}"
            assert stage in self._read, f"no read fell between two writes (stage {stage}): {what} was not tried"


def names(folder):
    return sorted(p.name for p in folder.iterdir())


def write_at(source, fd, offset, data):
    """Write at an offset, under the lock a reader through the same handle
    moves the position under."""
    with source.lock:
        os.lseek(fd, offset, os.SEEK_SET)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]


# --------------------------------------------------------------------------
# A file that leaves nothing behind
# --------------------------------------------------------------------------


def test_a_private_file_is_gone_with_its_process_however_it_ends(tmp_path):
    script = '''
fd = open_private(sys.argv[1])
os.write(fd, bytes(range(256)) * 4096)
ready()
'''
    with child(script, tmp_path / "rows") as process:
        if not WINDOWS:
            assert names(tmp_path) == [], "a file that is unlinked while open still has a name"
        ended(process)
        assert until(lambda: names(tmp_path) == []), (
            "delete-on-close did not delete the file of a process that was killed" if WINDOWS
            else "a file with no name came back when its process was killed")


def test_a_private_file_is_read_and_written_like_any_other(tmp_path):
    fd = open_private(tmp_path / "rows")
    try:
        source = K.FileSource(fd)
        write_at(source, fd, 0, b"abcdef" * 1000)
        assert source.read(6 * 999, 6) == b"abcdef", "a private file does not give back what was written to it"
    finally:
        os.close(fd)
    assert names(tmp_path) == [], "a private file outlives its last handle"


# --------------------------------------------------------------------------
# One file, appended to and cut back
# --------------------------------------------------------------------------


def test_an_open_file_is_cut_back_to_a_mark_and_appended_to_again(tmp_path):
    fd = open_private(tmp_path / "rows")
    try:
        source = K.FileSource(fd)
        kept = os.urandom(300_001)
        write_at(source, fd, 0, kept)
        mark = len(kept)
        for size in (1_000_000, 5, 70_000):
            write_at(source, fd, mark, b"\xee" * size)
            with source.lock:
                os.ftruncate(fd, mark)
            assert os.fstat(fd).st_size == mark, "an open file is not as long as it was cut to"
            with pytest.raises(K.BlockDamaged):
                source.read(mark, 1)
            assert source.read(0, mark) == kept, "cutting an open file changed what lies before the cut"
        after = os.urandom(65_537)
        write_at(source, fd, mark, after)
        assert source.read(0, mark + len(after)) == kept + after, "what is appended after a cut does not follow the mark"
    finally:
        os.close(fd)


def test_a_cut_leaves_other_readers_of_the_file_what_lies_before_it(tmp_path):
    """One reply's rows are cut away while others' are read: at ten points of
    the run, after an append and again after its cut, the writer goes on only
    once a read that began there was right."""
    what = "reading one part of a file while another is appended and cut"
    fd = open_private(tmp_path / "rows")
    kept = os.urandom(200_000)
    source = K.FileSource(fd)
    stages, stop = Stages(), threading.Event()

    def read(seed):
        rng = random.Random(seed)
        while not stop.is_set():
            began = stages.now
            a = rng.randrange(len(kept) - 900)
            try:
                right = source.read(a, 900) == kept[a:a + 900] or "other bytes"
            except BaseException as exc:  # noqa: BLE001 - every outcome is collected
                right = repr(exc)
            stages.outcome(began, right)

    write_at(source, fd, 0, kept)
    try:
        with reading([lambda k=k: read(k) for k in range(4)], stop, "readers of the file"):
            for k in range(200):
                write_at(source, fd, len(kept), bytes([k]) * 50_000)
                if k % 20 == 10:
                    stages.wait_for_a_read(what)
                with source.lock:
                    os.ftruncate(fd, len(kept))
                if k % 20 == 10:
                    stages.wait_for_a_read(what)
    finally:
        os.close(fd)
    assert not stages.wrong, f"{what}: {stages.wrong[:3]}"
    assert stages.now == 20 and stages.right >= 20


@pytest.mark.parametrize("at_offset", [True, False], ids=["pread", "seek"])
def test_many_threads_read_one_handle_at_their_own_offsets(tmp_path, monkeypatch, at_offset):
    if not at_offset:
        monkeypatch.setattr(K, "_pread", None)  # as on Windows
    data = b"".join(i.to_bytes(8, "little") for i in range(100_000))
    fd = open_private(tmp_path / "rows")
    outcomes: list = [[] for _ in range(8)]
    try:
        source = K.FileSource(fd)
        write_at(source, fd, 0, data)
        start = threading.Barrier(8)

        def read(k):
            rng = random.Random(k)
            start.wait(WAIT)
            for _ in range(300):
                a = rng.randrange(len(data) - 5000)
                try:
                    outcomes[k].append(source.read(a, 5000) == data[a:a + 5000])
                except Exception as exc:  # noqa: BLE001 - every outcome is collected
                    outcomes[k].append(repr(exc))

        all_ended(started(*(lambda k=k: read(k) for k in range(8))), "readers of one handle")
    finally:
        os.close(fd)
    wrong = [x for one in outcomes for x in one if x is not True]
    assert not wrong and all(len(one) == 300 for one in outcomes), f"threads that read one handle get each other's bytes: {wrong[:3]}"


# --------------------------------------------------------------------------
# Whose folder it is
# --------------------------------------------------------------------------


def test_the_lock_tells_a_live_processs_folder_from_a_dead_ones(tmp_path):
    script = '''
os.mkdir(sys.argv[1])
held = lock(os.path.join(sys.argv[1], "lock"))
assert held is not None
with open(os.path.join(sys.argv[1], "rows"), "wb") as f:
    f.write(b"left behind")
ready()
'''
    one, two = tmp_path / "one", tmp_path / "two"
    with child(script, one) as first, child(script, two) as second:
        for folder in (one, two):
            assert lock(folder / "lock") is None, "the lock of a live process was given to another: its rows would be deleted under it"
        ended(first)
        got: list = []
        assert until(lambda: got.append(lock(one / "lock")) or got[-1] is not None), (
            "the lock of a process that was killed is never given: what it left would stay for ever")
        assert lock(two / "lock") is None, "the lock of a live process was given away when another process ended"
        os.unlink(one / "rows")
        os.close(got[-1])
        os.unlink(one / "lock")
        one.rmdir()
        assert names(tmp_path) == ["two"] and names(two) == ["lock", "rows"], "clearing a dead process's folder touched a live one's"
        ended(second)
        got.clear()
        assert until(lambda: got.append(lock(two / "lock")) or got[-1] is not None), "the second lock is never given either"
        os.close(got[-1])


def test_a_lock_is_free_again_when_its_handle_closes(tmp_path):
    held = lock(tmp_path / "lock")
    assert held is not None, "a lock nobody has is refused"
    assert lock(tmp_path / "lock") is None, "one process can take a lock twice through two handles: two engines in it would share a folder"
    os.close(held)
    again = lock(tmp_path / "lock")
    assert again is not None, "a lock stays taken after its handle was closed"
    os.close(again)


# --------------------------------------------------------------------------
# Publishing a manifest
# --------------------------------------------------------------------------


def publish(folder, number):
    """Write manifest ``number`` whole under another name, then give it its
    own: a new name each time, so nothing is replaced."""
    tmp = folder / f".manifest-{number:06d}.tmp"
    with open(tmp, "xb") as f:
        f.write(json.dumps({"number": number, "blocks": list(range(2_000)), "end": True}).encode())
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, folder / f"manifest-{number:06d}.json")


def current(folder):
    """The latest manifest there is, read."""
    return json.loads(max(folder.glob("manifest-*.json")).read_bytes())


def test_a_manifest_is_published_whole_while_a_reader_holds_the_one_before(tmp_path):
    publish(tmp_path, 1)
    with open(tmp_path / "manifest-000001.json", "rb", buffering=0) as held:
        assert held.read(10), "the first manifest is empty"
        publish(tmp_path, 2)
        assert current(tmp_path)["number"] == 2, "a manifest is not there once it was given its name"
        # Only now, the second being there, is the first read: nothing of it
        # was kept from before (the handle has no buffer).
        held.seek(0)
        assert json.loads(held.read())["number"] == 1, "a reader lost the manifest it held when the next was published"
        if WINDOWS:
            with pytest.raises(PermissionError):
                os.unlink(held.name)
                pytest.fail("Windows deletes a file that is open: the engine need not wait for its readers")
        else:
            os.unlink(held.name)
            held.seek(0)
            assert json.loads(held.read())["number"] == 1, "a reader lost its file when the file's name was removed"
    if WINDOWS:
        os.unlink(tmp_path / "manifest-000001.json")
    assert names(tmp_path) == ["manifest-000002.json"]


def test_a_reader_never_finds_half_a_manifest(tmp_path):
    """Manifests are published one after another while a reader looks for the
    latest: at every tenth the writer goes on only once a look that began
    after it found that very one."""
    what = "finding the latest manifest while more are published"
    stages, stop = Stages(), threading.Event()
    published = 1
    publish(tmp_path, 1)

    def read():
        before = 0
        while not stop.is_set():
            began, at_least = stages.now, published
            try:
                found = current(tmp_path)
                right = found["end"] and max(before, at_least) <= found["number"] or f"number {found['number']} after {max(before, at_least)}"
                before = found["number"]
            except BaseException as exc:  # noqa: BLE001 - every outcome is collected
                right = repr(exc)
            stages.outcome(began, right)

    with reading([read], stop, "readers of the manifests"):
        for number in range(2, 60):
            publish(tmp_path, number)
            published = number
            if not number % 10:
                stages.wait_for_a_read(what)
    assert not stages.wrong, f"{what}: {stages.wrong[:3]}"
    assert stages.now == 5 and current(tmp_path)["number"] == 59


def test_a_manifest_replaced_in_place_is_the_old_one_or_the_new_one(tmp_path):
    """The other way: one name, replaced. Where a file that is open cannot be
    replaced, the attempt fails whole and can be made again."""
    path, tmp = tmp_path / "manifest.json", tmp_path / "new"
    path.write_bytes(b"old" * 1000)
    tmp.write_bytes(b"new" * 1000)
    with open(path, "rb") as held:
        try:
            os.replace(tmp, path)
            replaced = True
        except PermissionError:
            assert WINDOWS, "a file that is open cannot be replaced here"
            replaced = False
        assert held.read() == b"old" * 1000, "a reader of the replaced file reads something else"
        assert path.read_bytes() == (b"new" if replaced else b"old") * 1000, "replacing a file left neither the old nor the new"
    if not replaced:
        os.replace(tmp, path)
    assert path.read_bytes() == b"new" * 1000 and names(tmp_path) == ["manifest.json"]


# --------------------------------------------------------------------------
# Whose eyes
# --------------------------------------------------------------------------

#: The groups looked for in access rules on Windows, by the two letters the
#: system writes for them in any language.
GENERAL_GROUPS = {"WD": "everyone", "BU": "the machine's users", "AU": "whoever is logged on", "BG": "guests"}


def groups_named(path, tmp_path):
    """Which of :data:`GENERAL_GROUPS` the access rules of ``path`` name, as
    ``icacls`` writes them. That is all it says: another account, or another
    group, that may read the file is not found by it."""
    out = tmp_path / "access.txt"
    done = subprocess.run(["icacls", str(path), "/save", str(out)], capture_output=True, text=True, timeout=WAIT)
    assert done.returncode == 0, f"icacls does not give the access rules of {path.name}: {done.stdout[-500:]}{done.stderr[-500:]}"
    text = out.read_bytes().decode("utf-16-le")
    out.unlink()
    assert "D:" in text, f"icacls wrote something else than access rules: {text[:200]!r}"
    return [meaning for who, meaning in GENERAL_GROUPS.items() if f";;;{who})" in text]


def private_folder(tmp_path):
    """A folder and a file in it, made as private as the calls can say."""
    folder = tmp_path / "rows"
    os.mkdir(folder, 0o700)
    os.close(os.open(folder / "one", os.O_RDWR | os.O_CREAT | os.O_EXCL | BINARY, 0o600))
    return folder, folder / "one"


@pytest.mark.skipif(WINDOWS, reason="file modes say nothing on Windows")
def test_the_modes_of_a_private_folder_give_group_and_others_nothing(tmp_path):
    before = os.umask(0)  # the most open a user's settings can be
    try:
        paths = private_folder(tmp_path)
    finally:
        os.umask(before)
    modes = [os.stat(p).st_mode & 0o777 for p in paths]
    assert modes == [0o700, 0o600], f"a folder or file made for its owner has the modes {[oct(m) for m in modes]}"
    assert os.stat(paths[0]).st_uid == os.getuid(), "a folder this process makes belongs to somebody else"


@pytest.mark.skipif(not WINDOWS, reason="access rules are Windows'")
def test_no_general_group_is_named_in_the_rules_of_a_private_folder(tmp_path):
    """Looked for: the four of :data:`GENERAL_GROUPS`, and nothing else."""
    for path in private_folder(tmp_path):
        named = groups_named(path, tmp_path)
        assert not named, f"the access rules of {path.name} name {named}"


@pytest.mark.skipif(not WINDOWS, reason="access rules are Windows'")
def test_no_general_group_is_named_in_the_rules_of_the_local_data_folder(tmp_path):
    """The same four, in the rules of the folder cendat's own will be in.
    Nothing is written there."""
    local = os.environ.get("LOCALAPPDATA")
    assert local, "Windows does not say where the user's local data is"
    named = groups_named(Path(local), tmp_path)
    assert not named, f"the access rules of LOCALAPPDATA name {named}"
