import threading
import time

import pytest
import requests

from cendat_gui import fetch
from cendat_gui.fetch import (
    CatalogFormatError,
    FetchCancelled,
    FetchJob,
    FetchTimedOut,
    ca_bundle_path,
    count_datasets,
)

from .conftest import wait_until


def test_counts_datasets_and_reports_progress(server):
    seen = []
    result = FetchJob(f"{server}/catalog", chunk_size=16).run(lambda got, total: seen.append((got, total)))
    assert result.dataset_count == 7
    assert result.bytes_received > 0
    assert seen and seen[-1][1] == result.bytes_received
    assert seen[-1][0] == result.bytes_received


def test_tls_verification_uses_certifi_bundle():
    job = FetchJob()
    assert job.ca_bundle == ca_bundle_path()
    assert job.ca_bundle.endswith(".pem")


def test_verify_is_passed_to_requests(monkeypatch):
    captured = {}

    class Stop(Exception):
        pass

    def fake_get(self, url, **kwargs):
        captured.update(kwargs)
        raise Stop

    monkeypatch.setattr(requests.Session, "get", fake_get)
    with pytest.raises(Stop):
        FetchJob().run()
    assert captured["verify"] == ca_bundle_path()
    assert captured["stream"] is True


def test_http_error_raises(server):
    with pytest.raises(requests.HTTPError):
        FetchJob(f"{server}/error").run()


def test_wrong_shape_raises(server):
    with pytest.raises(CatalogFormatError):
        FetchJob(f"{server}/notcatalog").run()
    with pytest.raises(CatalogFormatError):
        count_datasets([1, 2])


@pytest.fixture
def no_socket_help(monkeypatch):
    """Make freeing the socket early a no-op, as it often is on Windows.

    Cancellation must not depend on it."""
    monkeypatch.setattr(fetch, "_free_socket", lambda sock: None)


def _run_in_thread(job, progress=None):
    outcome = {}

    def target():
        try:
            outcome["result"] = job.run(progress)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc
        outcome["returned_at"] = time.monotonic()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, outcome


def test_run_returns_promptly_after_cancel_even_if_the_read_stays_blocked(server, no_socket_help, request):
    job = FetchJob(f"{server}/stall")
    thread, outcome = _run_in_thread(job)
    time.sleep(0.5)  # headers and part of the body have arrived; the read is blocked
    assert thread.is_alive()
    cancelled_at = time.monotonic()
    job.cancel()
    thread.join(2)
    assert not thread.is_alive()
    assert outcome["returned_at"] - cancelled_at < 1.0
    assert isinstance(outcome.get("error"), FetchCancelled)
    assert job.cancelled
    # The abandoned download thread is still blocked, and that is allowed.
    assert job._thread.is_alive()
    request.node.http_server.stall_release.set()
    job._thread.join(5)
    assert not job._thread.is_alive()


def test_late_reply_after_cancel_changes_nothing(server, no_socket_help, request):
    calls = []
    job = FetchJob(f"{server}/late", chunk_size=1)
    thread, outcome = _run_in_thread(job, lambda got, total: calls.append(got))
    assert wait_until(lambda: calls, 5)
    job.cancel()
    thread.join(2)
    assert isinstance(outcome.get("error"), FetchCancelled)
    seen = len(calls)
    request.node.http_server.late_release.set()  # the rest of a valid catalog arrives
    job._thread.join(5)
    assert not job._thread.is_alive()
    assert len(calls) == seen
    assert job._outcome is None
    assert "result" not in outcome


def test_cancel_then_new_fetch_at_once(server, no_socket_help, request):
    old = FetchJob(f"{server}/stall")
    thread, outcome = _run_in_thread(old)
    time.sleep(0.3)
    old.cancel()
    thread.join(2)
    assert isinstance(outcome.get("error"), FetchCancelled)
    result = FetchJob(f"{server}/catalog").run()
    assert result.dataset_count == 7
    assert old._outcome is None
    request.node.http_server.stall_release.set()
    old._thread.join(5)
    assert old._outcome is None


def test_abandoned_read_is_bounded_by_the_read_timeout(server, no_socket_help):
    job = FetchJob(f"{server}/stall", read_timeout=0.5)
    thread, outcome = _run_in_thread(job)
    time.sleep(0.2)
    job.cancel()
    thread.join(2)
    assert isinstance(outcome.get("error"), FetchCancelled)
    job._thread.join(3)
    assert not job._thread.is_alive()


def test_cancel_before_start():
    job = FetchJob("http://127.0.0.1:9/never")
    job.cancel()
    with pytest.raises(FetchCancelled):
        job.run()


def test_runs_only_once(server):
    job = FetchJob(f"{server}/catalog")
    job.run()
    with pytest.raises(RuntimeError):
        job.run()


def test_time_limit_holds_while_the_read_is_blocked(server, no_socket_help):
    job = FetchJob(f"{server}/stall", time_limit=0.5)
    t0 = time.monotonic()
    with pytest.raises(FetchTimedOut):
        job.run()
    assert time.monotonic() - t0 < 1.5


def test_progress_callback_may_cancel(server):
    job = FetchJob(f"{server}/catalog", chunk_size=4)
    with pytest.raises(FetchCancelled):
        job.run(lambda got, total: job.cancel())
