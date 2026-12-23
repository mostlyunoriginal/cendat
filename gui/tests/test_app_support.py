"""The app's supporting plain modules: error text, the run log, the log's
key guard, the hand-over between two launches, the samples and the demo."""

import logging
import threading
from pathlib import Path

import pytest

from cendat.contracts import AttemptFinished, Issue, QueryError, RetryScheduled, ThrottleChanged, WorkFinished
from cendat.engine import Credential
from cendat.testing import TEST_KEY

from cendat_gui import applog, handover
from cendat_gui.context import EngineUnavailable, UnavailableEngine, for_demo
from cendat_gui.controller import Update
from cendat_gui.errors import describe, needs_key, unexpected
from cendat_gui.runlog import RunLog
from cendat_gui.samples import samples
from cendat_gui.store import StoreError
from cendat_gui.querytext import describe_query

RUN = "r-" + "0" * 16
WORK = "w000001"


def test_an_engine_error_is_said_in_the_users_terms():
    error = QueryError((
        Issue(code="query.bad_name", message="A variable name is 1 to 64 letters.", field="variables"),
        Issue(code="query.bad_scope", message="No such state.", field="within"),
    ))
    text = describe(error)
    assert text.splitlines() == ["In the variables: A variable name is 1 to 64 letters.",
                                 "In the geographies: No such state."]
    assert describe(StoreError("The session file is damaged.")) == "The session file is damaged."
    assert "Something went wrong" in describe(ZeroDivisionError("x"))
    assert "log.txt" in unexpected("log.txt")


def test_a_missing_key_is_recognised():
    error = QueryError(Issue(code="credential.missing", message="No key.", field=None))
    assert needs_key(error) and not needs_key(None)


def test_the_run_log_keeps_the_newest_entries_and_counts_retries():
    log = RunLog(max_entries=3)
    events = (
        RetryScheduled(run_id=RUN, seq=1, at=0.0, work_id=WORK, attempt=2, delay=1.0, reason="server_error"),
        ThrottleChanged(run_id=RUN, seq=2, at=0.0, host="api.census.gov", limit=4, reason="slow down"),
    )
    log.feed(Update(events=events))
    assert log.waiting_to_retry == 1 and log.throttle[1] == 4
    log.feed(Update(events=(AttemptFinished(run_id=RUN, seq=3, at=0.0, work_id=WORK, attempt=2, outcome="ok", rows=5),
                            WorkFinished(run_id=RUN, seq=4, at=0.0, work_id=WORK, state="answered", rows=5)),
                    dropped=2))
    assert log.waiting_to_retry == 0 and log.dropped == 2
    assert len(log.entries) == 3 and log.total_entries == 4
    assert log.entries[-1].outcome == "ok" and "5 rows" in log.entries[-1].text


def test_the_log_file_never_holds_a_key(tmp_path):
    credential = Credential(TEST_KEY)
    app_log = applog.open_log(tmp_path, lambda: (credential,))
    try:
        logger = logging.getLogger("cendat_gui.test")
        logger.warning("a message with %s in it", TEST_KEY)
        try:
            raise RuntimeError(f"failed with key={TEST_KEY}")
        except RuntimeError as exc:
            text = applog.log_unexpected(exc, app_log, "a test")
    finally:
        app_log.close()
    written = app_log.path.read_text(encoding="utf-8")
    assert "RuntimeError" in written and "Traceback" in written
    assert TEST_KEY not in written
    assert str(app_log.path) in text


def test_a_second_launch_hands_its_files_to_the_first(tmp_path):
    arrived = []
    got = threading.Event()

    def received(paths):
        arrived.append(paths)
        got.set()

    listener = handover.Listener(tmp_path, received)
    try:
        target = tmp_path / "q.cendat.json"
        assert handover.send(tmp_path, [str(target)])
        assert got.wait(10)
        assert len(arrived) == 1 and [Path(p) for p in arrived[0]] == [target]
    finally:
        listener.close()
    assert not handover.send(tmp_path, ["x"])  # nobody listens any more


def test_a_hand_off_without_the_token_is_refused(tmp_path):
    import json
    import socket

    arrived = []
    listener = handover.Listener(tmp_path, arrived.append)
    try:
        with socket.create_connection(("127.0.0.1", listener.port), timeout=5) as conn:
            conn.sendall(json.dumps({"token": "wrong", "files": ["x"]}).encode())
            conn.shutdown(socket.SHUT_WR)
            assert conn.recv(16) == b""
    finally:
        listener.close()
    assert arrived == []


def test_the_samples_are_queries_and_say_their_fields():
    for sample in samples():
        fields = describe_query(sample.query)
        assert all(fields.values()), sample.title


def test_the_unavailable_engine_refuses_with_a_message():
    engine = UnavailableEngine()
    with pytest.raises(EngineUnavailable) as caught:
        engine.start(samples()[0].query)
    assert "--demo" in describe(caught.value)
    assert engine.close() == ()


def test_the_demo_context_uses_a_throwaway_folder(tmp_path):
    ctx = for_demo(tmp_path, large_rows=100)
    root = ctx.root
    assert root.parent == tmp_path and ctx.has_key() and len(ctx.samples) == 4
    assert ctx.demo.check_key(Credential(TEST_KEY)) and not ctx.demo.check_key(Credential("Zx9" * 10 + "Q1"))
    ctx.close()
    assert not root.exists()
