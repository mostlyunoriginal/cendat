"""Real query shapes through the helper, on the production engine over the
recorded real metadata and replies.

For each shape (``recorded.SHAPES``) ``helper.plan()`` is compared with a
snapshot under ``snapshots/plans/``: the requests the plan sends (one line
each, in a stable order), each target's columns, the codes of its warnings
and ``plan.summary()``'s counts. Run with ``--update-snapshots`` to rewrite
the snapshots after an intended change, and read the diff.

``helper.get_data()`` then runs each shape whose every planned request has a
recording, and must send exactly what was planned and return complete
results with the planned columns.

A shape that needs a request with no recording is skipped, and the skip
names each such request in full (without the key), so that it can be
recorded live. No reply is ever made up.
"""

from __future__ import annotations

import difflib
from pathlib import Path

import pytest

from cendat.contracts import Result
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY
from cendat.testing.fake_api import HttpRequest

from .recorded import (
    SHAPES,
    MissingFromCatalog,
    Replay,
    UnrecordedRequestError,
    missing_for,
    plan_document,
    planned_urls,
    select,
    snapshot_text,
    unrecorded_message,
)

SNAPSHOTS = Path(__file__).resolve().parent / "snapshots" / "plans"


def read_snapshot(path: Path) -> str:
    """A stored snapshot as text with ``\\n`` line ends, however the checkout
    wrote them (git may give a Windows checkout ``\\r\\n``): read with
    universal newlines. Snapshots are written with ``\\n`` only."""
    with open(path, encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def replayed():
    made = Replay()
    yield made
    made.close()


def helper_on(replayed) -> CenDatHelper:
    return CenDatHelper(key=TEST_KEY, engine=replayed.engine(), reporter=None)


def planned(replayed, shape):
    """The helper with ``shape`` selected, and its plan; skipped, naming the
    requests, when the metadata it needs was never recorded."""
    helper = helper_on(replayed)
    try:
        select(helper, shape)
        plan = helper.plan(**shape["run"])
    except MissingFromCatalog as missing:
        pytest.skip(str(missing))
    except Exception:
        if replayed.unrecorded:
            pytest.skip(unrecorded_message(replayed.unrecorded))
        raise
    replayed.check()
    return helper, plan


# --------------------------------------------------------------------------
# The engine over the recordings
# --------------------------------------------------------------------------


def test_a_request_without_a_recording_is_refused_by_name_and_never_answered(replayed):
    url = f"https://api.census.gov/data/1999/nothing?get=X&for=state:*&key={TEST_KEY}"
    with pytest.raises(UnrecordedRequestError) as info:
        replayed.service(HttpRequest(url))
    message = str(info.value)
    assert "https://api.census.gov/data/1999/nothing?get=X&for=state:*" in message
    assert TEST_KEY not in message
    assert replayed.unrecorded == ("https://api.census.gov/data/1999/nothing?get=X&for=state:*",)
    with pytest.raises(UnrecordedRequestError, match="data/1999/nothing") as listed:
        replayed.check()
    assert TEST_KEY not in str(listed.value)


def test_a_recorded_reply_is_served_with_its_status_headers_and_body(replayed):
    # The service's refusal of a keyless request: a redirect, kept as it came.
    refusal = replayed.service(HttpRequest("https://api.census.gov/data/2023/acs/acs5?get=B01001_001E&for=state:44"))
    assert refusal.status == 302
    assert dict(refusal.headers)["Location"] == "https://api.census.gov/data/missing_key.html"
    assert dict(refusal.headers)["x-datawebapi-keyerror"] == "1"
    table = replayed.service(HttpRequest(
        f"https://api.census.gov/data/2023/acs/acs5?get=B01001_001E&for=county:*&in=state:10&key={TEST_KEY}"))
    assert table.status == 200
    assert table.body.startswith(b'[["B01001_001E", "state", "county"]')
    assert replayed.service.count("/data/2023/acs/acs5") == 2
    assert replayed.unrecorded == ()


def test_the_helper_reads_the_real_catalog_and_sends_its_metadata_requests_once(replayed):
    helper = helper_on(replayed)
    select(helper, SHAPES["counties_of_one_state"])
    helper.plan(**SHAPES["counties_of_one_state"]["run"])
    helper.plan(**SHAPES["counties_of_one_state"]["run"])
    urls = replayed.service.urls()
    assert urls[0] == "https://api.census.gov/data.json"
    assert len(urls) == len(set(urls)), urls
    assert all(TEST_KEY not in u for u in urls)
    assert replayed.data_urls() == ()  # planning sends no data request for this shape
    replayed.check()


# --------------------------------------------------------------------------
# What 1.0 plans for each real shape
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_the_plan_of_a_real_shape_matches_its_snapshot(name, replayed, request):
    shape = SHAPES[name]
    _, plan = planned(replayed, shape)
    actual = snapshot_text(plan_document(name, shape, plan))
    assert TEST_KEY not in actual
    path = SNAPSHOTS / f"{name}.json"
    if request.config.getoption("--update-snapshots", default=False):
        SNAPSHOTS.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(actual)
        return
    assert path.exists(), f"No snapshot {path.name}: run with --update-snapshots and read it."
    expected = read_snapshot(path)
    if actual != expected:
        diff = "".join(difflib.unified_diff(expected.splitlines(keepends=True), actual.splitlines(keepends=True),
                                            fromfile=f"snapshot/{path.name}", tofile="actual"))
        pytest.fail(f"The plan differs from the snapshot:\n{diff}", pytrace=False)


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_a_real_shape_fetches_exactly_what_it_planned(name, replayed):
    shape = SHAPES[name]
    helper, plan = planned(replayed, shape)
    missing = missing_for(replayed, plan)
    if missing:
        pytest.skip(unrecorded_message(missing))
    result = helper.get_data(**shape["run"], strict="data")
    assert isinstance(result, Result) and result.data_complete
    replayed.check()
    assert sorted(replayed.data_urls()) == sorted(planned_urls(plan))
    assert [tuple(c.name for c in s.columns) for s in result.sets] == [tuple(c) for c in plan.columns]
    assert all(s.n_rows > 0 for s in result.sets)


def test_a_snapshot_reads_the_same_with_windows_line_ends(tmp_path):
    original = SNAPSHOTS / "counties_of_one_state.json"
    lf = original.read_bytes().replace(b"\r\n", b"\n")
    assert b"\n" in lf and b"\r" not in lf
    as_lf, as_crlf = tmp_path / "lf.json", tmp_path / "crlf.json"
    as_lf.write_bytes(lf)
    as_crlf.write_bytes(lf.replace(b"\n", b"\r\n"))
    assert read_snapshot(as_crlf) == read_snapshot(as_lf) == lf.decode("utf-8")
