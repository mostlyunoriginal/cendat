"""The acceptance exercise through the real HTTP transport.

Every scenario of the exercise runs against the reference engine whose
sends go through :class:`cendat.engine.http.HttpTransport` (the real
client code: the URL and its check, the key, the prepared request, the
streaming read, decompression and the decoder) to the fake services over a
``requests`` transport adapter, in memory, with no socket
(:class:`cendat.testing.http.HttpHarness`). The faults, holds and the
trace are the exercise's own. Every body is gzip-compressed, so the
client's decompression is in the path (uncompressed bodies, and the other
encodings, are covered by the transport's own tests). The exercise runs
once: its two slowest scenarios (``paging_and_view``, and
``close_during_run_and_preview``, which waits out its quiet periods) take
as long through the fake transport.

The generated cases run through it too, from the seed in
``CENDAT_ACCEPTANCE_SEED`` (default 20261219) for
``CENDAT_HTTP_ACCEPTANCE_CASES`` cases (default 20: the first cases of
that seed's batch; 300 runs the whole batch the generated cases' own test
runs).
"""

from __future__ import annotations

import os
import random

import pytest

from cendat.testing.harness import AcceptanceHarness
from cendat.testing.http import HttpFakeTransport, HttpHarness

from . import acceptance as A
from . import test_acceptance as exercise
from . import test_acceptance_generated as generated

SCENARIOS = exercise.SCENARIOS
#: The scenarios that cannot run over HTTP, and why. None: every scenario
#: runs, unchanged.
CANNOT: dict = {}

SEED = int(os.environ.get("CENDAT_ACCEPTANCE_SEED", "20261219"))
CASES = int(os.environ.get("CENDAT_HTTP_ACCEPTANCE_CASES", "20"))


@pytest.fixture
def http_harness():
    h = HttpHarness(encoding="gzip")
    yield h
    h.close()


def test_the_harness_sends_over_http(http_harness):
    assert isinstance(http_harness, AcceptanceHarness)
    assert isinstance(http_harness.transport, HttpFakeTransport)
    assert http_harness.engine.transport is http_harness.transport


@pytest.mark.parametrize("scenario", [s for s in SCENARIOS if s not in CANNOT], ids=lambda f: f.__name__.removeprefix("exercise_"))
def test_acceptance_over_http(scenario, http_harness, tmp_path):
    try:
        scenario(http_harness, tmp_path)
    finally:
        A.close_sessions()


def test_the_harness_is_told_its_transport_and_refuses_any_other_kind():
    from cendat.testing import ReferenceHarness, WorldHarness

    h = HttpHarness()
    try:
        assert isinstance(h.transport, HttpFakeTransport) and h.sends() == ()
    finally:
        h.close()
    assert h.transport.http.closed  # the harness closes the transport it made
    with pytest.raises(TypeError):
        ReferenceHarness(transport=lambda api, **options: object())
    assert WorldHarness.__init__.__kwdefaults__["transport"].__name__ == "FakeTransport"


def test_every_send_of_the_exercise_crossed_the_adapter(tmp_path):
    h = HttpHarness()  # uncompressed, unlike the exercise above
    try:
        A.exercise_complete_cases(h, tmp_path)
        seen = h.transport.adapter.seen()
        sends = h.sends()
        assert len(seen) == len(sends) > 0
        # Two sends out at once may reach the adapter in one order and the
        # service in the other, so each request is set beside its own send.
        assert sorted(s.index for s in seen) == list(range(len(sends)))
        assert [sends[s.index].url for s in seen] == [_without_key(s.url) for s in seen]
    finally:
        A.close_sessions()
        h.close()


def _without_key(url):
    head, _, query = url.partition("?")
    kept = [p for p in query.split("&") if p and not p.startswith("key=")]
    return head + ("?" + "&".join(kept) if kept else "")


def test_generated_cases_over_http(tmp_path):
    h = HttpHarness(encoding="gzip")
    try:
        for case in range(CASES):
            rng = random.Random(SEED * 1_000_003 + case)
            try:
                generated.one_case(h, rng, f"generated-{SEED}-{case}", tmp_path / f"c{case}")
            except A.AcceptanceFailure as failure:
                raise A.AcceptanceFailure(failure.check, f"seed {SEED} case {case}: {failure}") from failure
            finally:
                A.close_sessions()
    finally:
        h.close()
