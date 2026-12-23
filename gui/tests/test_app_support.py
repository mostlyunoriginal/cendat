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
from cendat_gui.context import KeyNotChecked, MemoryKeychain, engine_check, for_app, for_demo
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


@pytest.mark.parametrize("code, refused", [
    ("credential.missing", False),
    ("credential.invalid", True),
    ("metadata.unavailable", False),
])
def test_a_refused_key_is_told_from_a_missing_one_by_its_code(code, refused):
    from cendat.contracts import CredentialError

    from cendat_gui.errors import key_refused

    error = CredentialError(Issue(code=code, message="Whatever the engine says.", field="key"))
    assert key_refused(error) is refused and not key_refused(None)
    assert needs_key(error) is code.startswith("credential.")  # the key dialog is the fix for either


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


def _fake_transport():
    from cendat.testing.fake_api import FakeCensusAPI
    from cendat.testing.transport import FakeTransport
    from cendat.testing.world import World

    return FakeTransport(FakeCensusAPI(World()))


def test_the_apps_engine_is_the_production_assembly_over_the_api(tmp_path):
    from cendat.engine import MetadataCatalog
    from cendat.testing.world import case_query

    transport = _fake_transport()
    ctx = for_app(tmp_path / "data", transport=transport, keychain_backend=MemoryKeychain())
    try:
        engine = ctx.engine
        assert isinstance(engine.catalog, MetadataCatalog) and engine.transport is transport
        # Made without a key: the provider's key is given to it when loaded.
        assert engine.sends_limit == ctx.settings.requests_in_flight
        assert ctx.requests_in_flight() == (0, ctx.settings.requests_in_flight)
        engine.set_credential(Credential(TEST_KEY))
        result = engine.start(case_query("counties")).result(timeout=30)
        try:
            assert result.complete
        finally:
            result.close()
    finally:
        assert ctx.close() == ()


def test_the_key_dialogs_check_is_the_engines(tmp_path):
    from cendat.testing.harness import Fault

    transport = _fake_transport()
    transport.api.accepted_keys = {TEST_KEY}
    ctx = for_app(tmp_path / "data", transport=transport, keychain_backend=MemoryKeychain())
    try:
        check = engine_check([ctx.engine])
        other = "Zx9" * 10 + "Q1"
        assert check(Credential(TEST_KEY)) is True
        assert check(Credential(other)) is False
        transport.inject(Fault("data", "fail_final"))
        with pytest.raises(KeyNotChecked) as caught:
            check(Credential(other))
        assert other not in str(caught.value) and TEST_KEY not in str(caught.value)
        # The key checked was not kept: the engine still has none.
        assert ctx.engine._credential_now() is None
        sent = [s for s in transport.sends() if s.run == "key-check"]
        assert len(sent) == 3 and all(s.endpoint == "data" for s in sent)
    finally:
        assert ctx.close() == ()


def test_the_demo_context_uses_a_throwaway_folder(tmp_path):
    ctx = for_demo(tmp_path, large_rows=100)
    root = ctx.root
    assert root.parent == tmp_path and ctx.has_key() and len(ctx.samples) == 4
    assert ctx.demo.check_key(Credential(TEST_KEY)) and not ctx.demo.check_key(Credential("Zx9" * 10 + "Q1"))
    ctx.close()
    assert not root.exists()


def test_the_app_gives_the_engine_its_own_limit_on_a_key_check(tmp_path):
    from cendat_gui.store.key import CHECK_TIME_LIMIT

    ctx = for_app(tmp_path / "data", transport=_fake_transport(), keychain_backend=MemoryKeychain())
    try:
        given = []
        real = ctx.engine.check_credential

        def spy(credential, **kwargs):
            given.append(kwargs.get("timeout"))
            return real(credential, **kwargs)

        ctx.engine.check_credential = spy
        assert ctx.keys._check(Credential(TEST_KEY)) is True  # the provider's check: the dialog's one call
        assert given == [CHECK_TIME_LIMIT] and engine_check([ctx.engine], timeout=2.5)(Credential(TEST_KEY))
        assert given == [CHECK_TIME_LIMIT, 2.5]
    finally:
        assert ctx.close() == ()


def test_a_cancelled_key_dialog_ends_the_engines_check_at_once_and_keeps_nothing(tmp_path):
    from cendat.engine import CancelToken
    from cendat.engine.inflight import hold
    from cendat.testing.fake_api import FakeCensusAPI
    from cendat.testing.harness import Fault
    from cendat.testing.transport import FakeTransport
    from cendat.testing.world import World

    class Stopping(FakeTransport):
        """Stops a held send when its cancel is set, as the HTTP transport
        notices a cancel between the steps of a send."""

        def _hold(self, gate, context, started):
            return hold(gate, context, self.clock, started, drop_on_cancel=True) == "released"

    transport = Stopping(FakeCensusAPI(World()))
    keychain = MemoryKeychain()
    ctx = for_app(tmp_path / "data", transport=transport, keychain_backend=keychain)
    held = transport.inject(Fault("data", "stall"))
    try:
        token = CancelToken()
        future = ctx.keys.set_key(TEST_KEY, remember=True, cancel=token)
        assert held.wait_entered(30) and ctx.engine.sends_in_flight == 1
        token.cancel()  # the dialog is cancelled while the check is on the wire
        outcome = future.result(timeout=30)
        assert outcome.kind == "cancelled"
        # The engine's send ended with the cancel, the hold never lifted.
        assert ctx.engine.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), 30)
        assert ctx.engine.sends_in_flight == 0
        # Nothing kept: no key held, none stored, none given to the engine.
        assert ctx.keys.credential is None and ctx.engine._credential_now() is None and keychain._store == {}
    finally:
        held.lift()
        assert ctx.close() == ()


def test_a_check_that_takes_no_cancel_is_called_with_the_key_alone():
    from cendat_gui.store.key import CredentialProvider, _takes_cancel

    def simple(credential):
        return True

    def keyed(credential, *, cancel=None):
        return True

    assert not _takes_cancel(simple) and _takes_cancel(keyed) and _takes_cancel(lambda c, **kw: True)
    provider = CredentialProvider(simple, backend=MemoryKeychain())
    try:
        assert provider._run_check(Credential(TEST_KEY), cancel=object()) is None  # accepted, cancel not passed
    finally:
        provider.close()
