"""Tests of the offline harness the unit suite runs in.

* The network guard (``tests/unit/conftest.py``): a socket to the internet
  fails the test.
* The replay layer (``tests/unit/replay.py``), which the recorder shares:
  the key is never part of a recording's identity, a request with no
  recording is named in full, and a recorded redirect is followed only
  when asked.
* ``census_key()`` of the recorder and of the live tests: a placeholder or
  an empty value is no key, and is never repeated in the reason.
"""

import importlib.util
import socket
from pathlib import Path

import pytest

import replay
from conftest import NetworkAccessError

TESTS_DIR = Path(__file__).resolve().parents[1]


def test_network_guard_blocks_sockets(no_network):
    with pytest.raises(NetworkAccessError, match="must not use the network"):
        socket.create_connection(("api.census.gov", 443), timeout=1)
    assert no_network  # the attempt was recorded ...
    no_network.clear()  # ... and cleared so this test itself passes.


def test_unrecorded_request_names_url_and_params():
    with pytest.raises(replay.UnrecordedRequestError) as info:
        replay.Recordings().get("https://api.census.gov/data/1999/nothing", params={"get": "X", "key": "k"})
    message = str(info.value)
    assert "https://api.census.gov/data/1999/nothing" in message
    assert '"get": "X"' in message
    assert "key" not in message.split("params", 1)[1].split("\n")[0]


def test_replay_ignores_key_parameter():
    with_key = replay.Recordings().get("https://api.census.gov/data/2023/acs/acs5/geography.json", params={"key": "k"})
    assert with_key.status_code == 200
    assert "fips" in with_key.json()


PROBE_URL = "https://api.census.gov/data/2023/acs/acs5"
PROBE_PARAMS = {"get": "B01001_001E", "for": "state:44"}


def test_replay_follows_a_recorded_redirect_only_when_asked():
    recordings = replay.Recordings()
    followed = recordings.get(PROBE_URL, params=PROBE_PARAMS)
    assert followed.status_code == 200
    assert followed.history[0].status_code == 302
    assert followed.url.endswith("missing_key.html")
    assert "Missing Key" in followed.text
    held = recordings.get(PROBE_URL, params=PROBE_PARAMS, allow_redirects=False)
    assert held.status_code == 302 and held.history == []
    assert held.headers["Location"] == "https://api.census.gov/data/missing_key.html"


# --- Placeholder key: treated as no key by the recorder and integration tests --


def _load_module(relative_path):
    path = TESTS_DIR / relative_path
    spec = importlib.util.spec_from_file_location(path.stem + "_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "relative_path", ["tools/record_fixtures.py", "integration/test_parent_combos.py"]
)
@pytest.mark.parametrize(
    "value, usable, reason_word",
    [
        (None, False, "not set"),
        ("", False, "not set"),
        ("REPLACE_WITH_YOUR_CENSUS_API_KEY", False, "placeholder"),
        ("replace-me", False, "placeholder"),
        ("0123456789abcdef", True, None),
    ],
)
def test_census_key_helper(monkeypatch, relative_path, value, usable, reason_word):
    if not (TESTS_DIR / relative_path).is_file():
        # The sdist ships tests/unit but not tests/tools or tests/integration.
        pytest.skip(f"tests/{relative_path} is not present in this tree (not in the sdist)")
    module = _load_module(relative_path)
    if value is None:
        monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    else:
        monkeypatch.setenv("CENSUS_API_KEY", value)
    key, reason = module.census_key()
    if usable:
        assert key == value and reason is None
    else:
        assert key is None and reason_word in reason
        if value:
            assert value not in reason
