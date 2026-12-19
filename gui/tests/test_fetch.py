import threading
import time

import pytest
import requests

from cendat_gui.fetch import (
    CatalogFormatError,
    FetchCancelled,
    FetchJob,
    FetchTimedOut,
    ca_bundle_path,
    count_datasets,
)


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


def _run_in_thread(job):
    outcome = {}
    started = threading.Event()

    def target():
        try:
            outcome["result"] = job.run(lambda got, total: started.set())
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=target)
    thread.start()
    return thread, started, outcome


def test_cancel_wakes_a_stalled_read_promptly(server):
    job = FetchJob(f"{server}/stall")
    thread, started, outcome = _run_in_thread(job)
    # The server has sent headers and a partial chunk; the read is now blocked.
    time.sleep(0.5)
    assert thread.is_alive()
    t0 = time.monotonic()
    job.cancel()
    thread.join(5)
    assert not thread.is_alive()
    assert time.monotonic() - t0 < 2
    assert isinstance(outcome.get("error"), FetchCancelled)
    assert job.cancelled


def test_cancel_before_start():
    job = FetchJob("http://127.0.0.1:9/never")
    job.cancel()
    with pytest.raises(FetchCancelled):
        job.run()


def test_time_limit(server):
    job = FetchJob(f"{server}/stall", time_limit=0.5)
    t0 = time.monotonic()
    with pytest.raises(FetchTimedOut):
        job.run()
    assert time.monotonic() - t0 < 3
