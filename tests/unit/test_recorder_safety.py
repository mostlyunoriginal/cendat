"""Key-handling safeguards of the fixture recorder, ``tests/tools/record_fixtures.py``.

The recorder is a developer tool that sends the API key. These tests replace
``requests.get`` with fakes (nothing reaches the network) and check that it
never follows a redirect and that nothing it raises or prints carries the key.

``tests/tools`` is not shipped in the sdist, so this module skips itself when
the recorder is absent.
"""

import importlib.util
import json
import traceback
from pathlib import Path

import pytest
import requests

RECORDER_PATH = Path(__file__).resolve().parents[1] / "tools" / "record_fixtures.py"

if not RECORDER_PATH.is_file():
    pytest.skip(
        "tests/tools/record_fixtures.py is not present in this tree (not in the sdist)",
        allow_module_level=True,
    )

FAKE_KEY = "0123456789abcdef0123456789abcdef01234567"
URL = "https://api.census.gov/data/2023/acs/acs5"
PARAMS = {"get": "B01001_001E", "for": "county:*", "in": "state:10"}


def _load_recorder():
    spec = importlib.util.spec_from_file_location("record_fixtures_under_test", RECORDER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


recorder = _load_recorder()


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, url=URL):
        self.status_code = status_code
        self._body = [["B01001_001E", "state", "county"], ["1", "10", "001"]] if body is None else body
        self.headers = headers or {}
        self.url = url
        self.history = []

    def json(self):
        if isinstance(self._body, str):
            raise ValueError("not JSON")
        return self._body

    @property
    def text(self):
        return self._body if isinstance(self._body, str) else json.dumps(self._body)


@pytest.fixture
def calls(monkeypatch, tmp_path):
    """Point the recorder at a temporary directory, drop its pause, and return
    the list of (url, kwargs) it sends; set ``calls.reply`` to the fake."""
    monkeypatch.setattr(recorder, "PAUSE", 0)
    monkeypatch.setattr(recorder.replay, "RECORDED_DIR", tmp_path / "recorded")

    class Calls(list):
        reply = staticmethod(lambda url, **kwargs: FakeResponse())

    sent = Calls()

    def fake_get(url, **kwargs):
        sent.append((url, kwargs))
        return sent.reply(url, **kwargs)

    monkeypatch.setattr(recorder.requests, "get", fake_get)
    return sent


def _everything_said(exc, capsys):
    """The exception's message, repr, formatted traceback and its whole chain,
    plus everything printed."""
    parts = [str(exc), repr(exc), "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))]
    seen = exc
    while seen is not None:
        parts.append(repr(seen))
        seen = seen.__cause__ or seen.__context__
    out, err = capsys.readouterr()
    return "\n".join(parts + [out, err])


def test_keyed_request_sends_the_key_and_never_follows_redirects(calls):
    rec = recorder.Recorder(force=True, key=FAKE_KEY)
    body = rec.record(URL, PARAMS, with_key=True)
    assert body[1] == ["1", "10", "001"]
    (url, kwargs), = calls
    assert kwargs["allow_redirects"] is False
    assert kwargs["params"]["key"] == FAKE_KEY
    assert "key" not in PARAMS
    stored = next((recorder.replay.RECORDED_DIR).iterdir()).read_text(encoding="utf-8")
    assert FAKE_KEY not in stored


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_on_a_keyed_request_is_a_failure_named_without_its_query(calls, capsys, status):
    calls.reply = lambda url, **kwargs: FakeResponse(
        status,
        body="<html>moved</html>",
        headers={"Location": f"https://elsewhere.example.org/landing?key={FAKE_KEY}&x=1#frag"},
        url=f"{URL}?key={FAKE_KEY}",
    )
    rec = recorder.Recorder(force=True, key=FAKE_KEY)
    with pytest.raises(recorder.RecorderError) as info:
        rec.record(URL, PARAMS, with_key=True)
    message = str(info.value)
    assert str(status) in message
    assert "https://elsewhere.example.org/landing" in message
    assert "?" not in message.split("redirect to", 1)[1]
    assert FAKE_KEY not in _everything_said(info.value, capsys)
    assert len(calls) == 1  # the redirect was not followed
    assert not recorder.replay.RECORDED_DIR.exists() or not any(
        recorder.replay.RECORDED_DIR.iterdir()
    )


def test_redirect_whose_target_path_echoes_the_key_is_redacted(calls, capsys):
    calls.reply = lambda url, **kwargs: FakeResponse(
        302, body="", headers={"Location": f"https://api.census.gov/{FAKE_KEY}/x?key={FAKE_KEY}"}
    )
    rec = recorder.Recorder(force=True, key=FAKE_KEY)
    with pytest.raises(recorder.RecorderError) as info:
        rec.fetch(URL, PARAMS, with_key=True)
    assert "https://api.census.gov/[REDACTED]/x" in str(info.value)
    assert FAKE_KEY not in _everything_said(info.value, capsys)


@pytest.mark.parametrize(
    "error",
    [requests.ConnectionError, requests.Timeout, requests.exceptions.SSLError, ValueError],
)
def test_transport_failure_does_not_carry_the_keyed_url(calls, capsys, error):
    def explode(url, **kwargs):
        raise error(
            f"HTTPSConnectionPool(host='api.census.gov', port=443): Max retries exceeded "
            f"with url: /data/2023/acs/acs5?get=B01001_001E&key={FAKE_KEY}"
        )

    calls.reply = explode
    rec = recorder.Recorder(force=True, key=FAKE_KEY)
    with pytest.raises(recorder.RecorderError) as info:
        rec.record(URL, PARAMS, with_key=True)
    message = str(info.value)
    assert error.__name__ in message
    assert URL in message
    assert info.value.__cause__ is None and info.value.__context__ is None
    assert FAKE_KEY not in _everything_said(info.value, capsys)


def test_missing_key_probe_still_records_the_expected_302(calls, capsys):
    location = "https://api.census.gov/data/missing_key.html"

    def reply(url, **kwargs):
        if url == location:
            return FakeResponse(200, body="<html>missing key</html>", url=location)
        return FakeResponse(302, body="<html>302</html>", headers={"Location": location})

    calls.reply = reply
    rec = recorder.Recorder(force=True, key=FAKE_KEY)
    rec.record_missing_key_redirect()
    assert [url for url, _ in calls] == [recorder.MISSING_KEY_PROBE[0], location]
    assert all(kwargs["allow_redirects"] is False for _, kwargs in calls)
    assert all("key" not in kwargs["params"] for _, kwargs in calls)
    files = sorted(recorder.replay.RECORDED_DIR.iterdir())
    assert len(files) == 2
    for path in files:
        assert FAKE_KEY not in path.read_text(encoding="utf-8")
    out, err = capsys.readouterr()
    assert FAKE_KEY not in out + err


def test_without_query_strips_userinfo_query_and_fragment():
    shown = recorder._without_query(
        f"https://user:{FAKE_KEY}@api.census.gov:8443/data/x.json?key={FAKE_KEY}#f", FAKE_KEY
    )
    assert shown == "https://api.census.gov:8443/data/x.json"


# --- The data requests planned by the 1.0 engine ------------------------------

#: The recordings in the tree (the ``calls`` fixture points the recorder at
#: an empty folder for what it writes).
RECORDED = recorder.replay.RECORDED_DIR


def _planned():
    specs, _blocked = recorder.planned_specs(folder=RECORDED)
    assert specs, "no shape could be planned from the recordings"
    return specs


def test_planned_specs_are_data_requests_exactly_as_the_engine_planned_them():
    planned, _blocked = recorder.plan_shapes(folder=RECORDED)
    engine_ids = {recorder.replay.request_id(url) for urls in planned.values() for url in urls}
    specs = _planned()
    assert {recorder.replay.request_id(url, params) for url, params in specs} == engine_ids
    for url, params in specs:
        assert url.startswith("https://api.census.gov/data/")
        assert "key" not in params and params["for"]


def test_every_keyed_and_planned_spec_is_sent_keyed_without_redirects_and_stored_without_the_key(calls):
    rec = recorder.Recorder(force=True, key=FAKE_KEY)
    specs = recorder.keyed_specs() + _planned()
    for url, params in specs:
        rec.record(url, params, with_key=True)
    assert len(calls) == len(specs)
    for (url, kwargs), (spec_url, spec_params) in zip(calls, specs):
        assert url == spec_url
        assert kwargs["allow_redirects"] is False
        assert kwargs["params"] == {**spec_params, "key": FAKE_KEY}
        assert "key" not in spec_params  # the spec itself is never given the key
    for path in recorder.replay.RECORDED_DIR.iterdir():
        stored = path.read_text(encoding="utf-8")
        assert FAKE_KEY not in stored
        assert '"key"' not in stored


def test_a_redirect_on_a_planned_spec_is_a_failure_and_is_not_followed(calls, capsys):
    calls.reply = lambda url, **kwargs: FakeResponse(
        302, body="", headers={"Location": f"https://api.census.gov/data/invalid_key.html?key={FAKE_KEY}"})
    rec = recorder.Recorder(force=True, key=FAKE_KEY)
    for url, params in _planned():
        with pytest.raises(recorder.RecorderError) as info:
            rec.record(url, params, with_key=True)
        assert FAKE_KEY not in _everything_said(info.value, capsys)
    assert len(calls) == len(_planned())
    assert not recorder.replay.RECORDED_DIR.exists() or not any(recorder.replay.RECORDED_DIR.iterdir())


def test_the_dry_run_sends_nothing_and_shows_no_key(monkeypatch, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError("the dry run sent a request")

    monkeypatch.setattr(recorder.requests, "get", refuse)
    monkeypatch.setenv("CENSUS_API_KEY", FAKE_KEY)
    recorder.main(["--dry-run"])
    out, err = capsys.readouterr()
    assert FAKE_KEY not in out + err
    assert "https://api.census.gov/data.json" in out
    for url, params in _planned():
        assert recorder.replay.fixture_filename(url, params) in out


def test_plan_shape_prints_the_planned_requests_and_sends_nothing(monkeypatch, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError("planning sent a request")

    monkeypatch.setattr(recorder.requests, "get", refuse)
    recorder.main(["--plan-shape", "tracts_of_one_county"])
    out = capsys.readouterr().out
    assert out.strip() == ("tracts_of_one_county: https://api.census.gov/data/2023/acs/acs5"
                           "?for=tract:*&get=B01001_001E&in=state:10 county:003")
    with pytest.raises(recorder.RecorderError, match="No shape is called"):
        recorder.main(["--plan-shape", "no_such_shape"])
