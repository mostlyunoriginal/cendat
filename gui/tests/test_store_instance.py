import os
import subprocess
import sys
from pathlib import Path

import pytest

import cendat_gui
from cendat_gui.store import paths
from cendat_gui.store.instance import InstanceLock, held_elsewhere
from cendat_gui.store.jsonfile import StoreError

CHILD = """
import os, sys
from cendat_gui.store.instance import InstanceLock
lock = InstanceLock(sys.argv[1])
print("held" if lock.acquire() else "refused", flush=True)
sys.stdin.readline()
os._exit(0)  # dies without releasing anything
"""


def _child(lock_path):
    env = dict(os.environ)
    src = str(Path(cendat_gui.__file__).resolve().parents[1])
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.Popen([sys.executable, "-c", CHILD, str(lock_path)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, env=env)


def test_held_contended_and_released(tmp_path):
    path = tmp_path / "instance.lock"
    first = InstanceLock(path)
    assert first.acquire() and first.held
    assert first.acquire()  # already held by this object
    second = InstanceLock(path)
    assert not second.acquire() and not second.held
    assert held_elsewhere(path)
    with pytest.raises(StoreError) as info:
        with InstanceLock(path):
            pass
    assert info.value.code == "locked"
    first.release()
    assert not held_elsewhere(path)
    assert second.acquire()
    second.release()


def test_a_process_that_dies_without_cleaning_up_releases_the_lock(tmp_path):
    path = tmp_path / "instance.lock"
    child = _child(path)
    try:
        assert child.stdout.readline().strip() == "held"
        assert held_elsewhere(path)
        assert not InstanceLock(path).acquire()
        child.stdin.write("go\n")
        child.stdin.flush()
        assert child.wait(timeout=60) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(10)
        child.stdin.close()
        child.stdout.close()
    assert path.exists()  # the file is left behind, and does not matter
    lock = InstanceLock(path)
    assert lock.acquire()
    lock.release()


def test_a_second_process_finds_out_that_another_holds_it(tmp_path):
    path = tmp_path / "instance.lock"
    lock = InstanceLock(path)
    assert lock.acquire()
    child = _child(path)
    try:
        assert child.stdout.readline().strip() == "refused"
        child.stdin.write("go\n")
        child.stdin.flush()
        assert child.wait(timeout=60) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(10)
        child.stdin.close()
        child.stdout.close()
        lock.release()


# ---------------------------------------------------------------- paths


def test_data_dir_by_platform(tmp_path):
    home = tmp_path / "home"
    local = str(tmp_path / "Local")
    assert paths.data_dir(environ={"LOCALAPPDATA": local}, platform="win32", home=home) == Path(local) / "cendat"
    assert paths.data_dir(environ={}, platform="win32", home=home) == home / "AppData" / "Local" / "cendat"
    assert paths.data_dir(environ={}, platform="darwin", home=home) == home / "Library" / "Application Support" / "cendat"
    xdg = str(tmp_path / "xdg")
    assert paths.data_dir(environ={"XDG_DATA_HOME": xdg}, platform="linux", home=home) == Path(xdg) / "cendat"
    assert paths.data_dir(environ={"XDG_DATA_HOME": "relative"}, platform="linux", home=home) == (
        home / ".local" / "share" / "cendat")


def test_data_dir_is_always_overridable(tmp_path):
    assert paths.data_dir(tmp_path / "x", environ={paths.OVERRIDE_VARIABLE: "/elsewhere"}) == tmp_path / "x"
    forced = str(tmp_path / "forced")
    assert paths.data_dir(environ={paths.OVERRIDE_VARIABLE: forced}, platform="darwin") == Path(forced)


def test_layout(tmp_path):
    layout = paths.Layout(tmp_path / "data").create()
    assert layout.session_dir.is_dir()
    names = [p.relative_to(tmp_path / "data").as_posix() for p in
             (layout.session_file, layout.library_dir, layout.recents_file, layout.settings_file, layout.lock_file)]
    assert names == ["session.json", "library", "recents.json", "settings.json", "instance.lock"]
