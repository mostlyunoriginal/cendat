"""The hand-over between two launches: the one channel into the running app
from outside. Module level, then two real processes."""

import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cendat.testing import county_case

from cendat_gui import handover
from cendat_gui.store.guard import NO_KEYS
from cendat_gui.store.querydoc import save_query_file

BOUND = 10.0


@pytest.fixture
def listener(tmp_path):
    arrived = []
    got = threading.Event()

    def received(paths):
        arrived.append(paths)
        got.set()

    made = handover.Listener(tmp_path, received)
    made.arrived, made.got = arrived, got
    yield made
    made.close()


def _send_raw(port, payload):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        try:
            conn.sendall(payload)
            conn.shutdown(socket.SHUT_WR)
            return conn.recv(16)
        except OSError:
            return b""


def test_the_listener_is_on_the_loopback_address_only(listener):
    assert listener._socket.getsockname()[0] == "127.0.0.1"


def test_the_token_file_is_private_and_removed_at_close(tmp_path):
    made = handover.Listener(tmp_path, lambda paths: None)
    path = tmp_path / handover.FILE_NAME
    assert path.exists()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    made.close()
    assert not path.exists()


def test_a_message_without_the_right_token_is_dropped(listener):
    payload = json.dumps({"token": "0" * 32, "files": ["/x.cendat.json"]}).encode()
    assert _send_raw(listener.port, payload) == b""
    assert listener.arrived == []


def test_a_message_longer_than_the_bound_is_dropped(tmp_path, listener):
    token = json.loads((tmp_path / handover.FILE_NAME).read_text(encoding="utf-8"))["token"]
    payload = json.dumps({"token": token, "files": ["x" * (handover.MAX_BYTES + 10)]}).encode()
    assert _send_raw(listener.port, payload) != b"ok"
    assert listener.arrived == []


@pytest.mark.parametrize("files", [{"a": 1}, [1, 2], "a path", [["nested"]]])
def test_only_a_list_of_paths_is_accepted(tmp_path, listener, files):
    token = json.loads((tmp_path / handover.FILE_NAME).read_text(encoding="utf-8"))["token"]
    assert _send_raw(listener.port, json.dumps({"token": token, "files": files}).encode()) == b""
    assert listener.arrived == []


def test_paths_with_the_token_are_handed_on(tmp_path, listener):
    target = tmp_path / "q.cendat.json"
    assert handover.send(tmp_path, [str(target)])
    assert listener.got.wait(BOUND)
    assert [Path(p) for p in listener.arrived[0]] == [target]


# --------------------------------------------------------------------------
# Two real processes
# --------------------------------------------------------------------------


def _env(data):
    env = {k: v for k, v in os.environ.items() if k.upper() != "CENSUS_API_KEY"}
    env["CENDAT_GUI_DATA_DIR"] = str(data)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    return env


def _wait(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


def _tabs(data):
    try:
        return json.loads((data / "session.json").read_text(encoding="utf-8"))["tabs"]
    except (OSError, ValueError, KeyError):
        return []


@pytest.mark.process
def test_a_second_launch_hands_its_file_to_the_first_and_exits(tmp_path):
    """Runs in the ordinary suite on every system (CI included); it starts
    two copies of the app offscreen, and takes a few seconds."""
    data = tmp_path / "data"
    query = tmp_path / "counties.cendat.json"
    save_query_file(query, county_case().query, None, NO_KEYS)
    env = _env(data)
    with open(tmp_path / "first.log", "wb") as log:
        first = subprocess.Popen([sys.executable, "-m", "cendat_gui", "--demo"], env=env, stdout=log,
                                 stderr=subprocess.STDOUT)
        try:
            assert _wait(lambda: (data / handover.FILE_NAME).exists() or first.poll() is not None, 60)
            assert first.poll() is None, (tmp_path / "first.log").read_text(errors="replace")
            started = time.monotonic()
            second = subprocess.run([sys.executable, "-m", "cendat_gui", "--demo", str(query)], env=env,
                                    capture_output=True, timeout=60)
            took = time.monotonic() - started
            assert second.returncode == 0, second.stderr.decode(errors="replace")
            assert took < 30
            assert _wait(lambda: any(t["name"] == "counties" for t in _tabs(data)), 60)
            opened = next(t for t in _tabs(data) if t["name"] == "counties")
            assert opened["running"] is False and opened["view"]["badge"] == "idle"  # opened, nothing run
            assert opened["query"] is not None
        finally:
            first.terminate()
            try:
                first.wait(30)
            except subprocess.TimeoutExpired:
                first.kill()
                first.wait(30)
