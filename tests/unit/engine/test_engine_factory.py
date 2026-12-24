"""An engine over the Census services made in one call: ``create_engine``.

The production assembly (a real clock, one register shared by the engine
and its catalog, the catalog over the engine's transport, the engine's
metadata read from the catalog), tested over the test kit's fake services
at the transport: nothing here touches a network."""

import threading

import pytest

from cendat.contracts import CredentialError, EngineSettings, LevelRef, RunStateError
from cendat.engine import CatalogMetadata, Credential, MetadataCatalog, create_engine
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.http import HttpTransport
from cendat.testing import TEST_KEY
from cendat.testing.fake_api import FakeCensusAPI
from cendat.testing.harness import Fault
from cendat.testing.transport import FakeTransport
from cendat.testing.world import ACS5_2023, LISTED, MICRO, World, case_query

WAIT = 30.0
OTHER_KEY = "fedcba9876543210fedcba9876543210"
STATE = LevelRef(name="state", sumlev="040", requires=())
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))


def _fake(clock=None):
    clock = clock if clock is not None else VirtualClock()
    return FakeTransport(FakeCensusAPI(World()), clock=clock), clock


@pytest.fixture
def fake():
    transport, clock = _fake()
    made = []
    yield transport, clock, made
    transport.lift_all()
    for engine in made:
        assert engine.close(5) == ()


def test_the_engine_is_assembled_from_the_production_pieces(fake):
    transport, _, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    made.append(engine)
    assert type(engine.clock) is Clock  # a real clock, not the virtual one
    assert isinstance(engine.catalog, MetadataCatalog)
    assert isinstance(engine._metadata, CatalogMetadata) and engine._metadata.catalog is engine.catalog
    assert engine.catalog.supervisor is engine.supervisor  # one register
    assert engine.transport is transport
    assert engine.sends_limit == EngineSettings().max_in_flight and engine.sends_in_flight == 0
    result = engine.start(case_query("counties")).result(timeout=WAIT)
    try:
        assert result.complete and result.catalog_generation == engine.catalog.generation == 1
    finally:
        result.close()


def test_the_settings_size_the_shared_limit_and_the_arguments_are_checked(fake):
    transport, clock, made = fake
    engine = create_engine(transport=transport, clock=clock, settings=EngineSettings(max_in_flight=3))
    made.append(engine)
    assert engine.sends_limit == 3 and engine.clock is clock
    with pytest.raises(TypeError):
        create_engine(TEST_KEY, transport=transport)
    with pytest.raises(TypeError):
        create_engine(settings=object(), transport=transport)
    with pytest.raises(TypeError):
        create_engine(transport=transport, requires_key="yes")


def test_without_a_transport_it_makes_the_http_transport_and_closes_it_with_the_engine():
    engine = create_engine(Credential(TEST_KEY), settings=EngineSettings(max_in_flight=4))
    transport = engine.transport
    assert isinstance(transport, HttpTransport) and not transport.closed
    assert engine.close(5) == ()  # nothing was sent: nothing touched a network
    assert transport.closed


def test_a_given_transport_is_the_callers_and_stays_open(fake):
    transport, _, _ = fake
    closed = []
    transport.close = lambda: closed.append(True)
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    assert engine.close(5) == () and closed == []


def test_set_credential_changes_the_key_the_catalogs_next_listing_sends(fake):
    transport, _, made = fake
    transport.api.accepted_keys = {OTHER_KEY}
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    made.append(engine)
    with pytest.raises(CredentialError):
        engine.catalog.codes(ACS5_2023, STATE)
    engine.set_credential(Credential(OTHER_KEY))
    listing = engine.catalog.codes(ACS5_2023, STATE)
    assert {r.code for r in listing} == {"10", "44", "72"}
    engine.set_credential(None)
    engine.catalog.refresh()
    with pytest.raises(CredentialError) as caught:
        engine.catalog.codes(ACS5_2023, STATE)
    assert caught.value.codes == ("credential.missing",)


def test_after_close_the_catalog_holds_no_key(fake):
    transport, _, _ = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    catalog = engine.catalog
    assert engine.close(5) == ()
    assert catalog._current_credential() is None and catalog._held_now() == ()


def _counting_refusals(supervisor, name_part):
    """An event set when a send whose name holds ``name_part`` is not granted
    a place at once (every place held)."""
    refused = threading.Event()
    real = supervisor.grants.ask

    def ask(requester, want, wake):
        waiter = real(requester, want, wake)
        if waiter.state == "waiting" and name_part in want.name:
            refused.set()
        return waiter

    supervisor.grants.ask = ask
    return refused


def test_catalog_fetches_and_run_sends_share_one_limit_and_close_names_a_fetch(fake):
    transport, _, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport, settings=EngineSettings(max_in_flight=2),
                           clock=VirtualClock())
    wire = transport.wire
    query = case_query("counties")
    # The catalog's documents of the query's product, read before the holds.
    assert engine.plan(query).query == query
    first = transport.inject(Fault("data", "stall", times=1))
    run_a = engine.start(query)
    assert first.wait_entered(WAIT)
    # A catalog fetch of another product holds the second place.
    held_fetch = transport.inject(Fault("metadata", "stall", product=MICRO))
    outcome = []
    reader = threading.Thread(target=lambda: outcome.append(_call(engine.catalog.levels, MICRO)), name="test-catalog-reader")
    reader.start()
    try:
        assert held_fetch.wait_entered(WAIT)
        assert wire.in_flight() == 2 and engine.sends_in_flight == 2
        # A second run's data request finds every place held, and waits.
        refused = _counting_refusals(engine.supervisor, "cendat-send-")
        run_b = engine.start(query)
        assert refused.wait(WAIT)
        assert wire.in_flight() == 2 and wire.peak() == 2
        # close() names the catalog's fetch (and its send) while it runs.
        left = engine.close(0.2)
        assert any(n.startswith("cendat-fetch-geography-test/micro") for n in left)
        assert any(n.startswith("cendat-send-fetch-geography-test/micro") for n in left)
    finally:
        transport.lift_all()
        reader.join(WAIT)
    assert engine.close(5) == ()
    assert wire.peak() <= 2 and engine.supervisor.peak_sends() <= 2
    assert run_a.wait(WAIT) and run_b.wait(WAIT)
    for run in (run_a, run_b):
        try:
            run.result(timeout=WAIT).close()
        except Exception:  # noqa: BLE001 - cancelled by close(): either ending is the run's
            pass
    assert outcome


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - returned to the test
        return exc


def test_a_closed_engine_refuses_a_key_check(fake):
    transport, _, _ = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    assert engine.close(5) == ()
    with pytest.raises(RunStateError):
        engine.check_credential()


def test_the_listed_product_lists_its_counties_through_the_production_assembly(fake):
    transport, _, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    made.append(engine)
    result = engine.start(case_query("tracts")).result(timeout=WAIT)
    try:
        assert result.complete
        lookups = [s for s in transport.sends() if s.kind == "lookup" and s.run == result.run_id]
        assert lookups and all(s.product == LISTED and s.level == "county" for s in lookups)
    finally:
        result.close()


# --------------------------------------------------------------------------
# What the app reads: requests in flight, and a key check
# --------------------------------------------------------------------------


def _texts(*values):
    """Every text a value can be shown as: str, repr and, for an error,
    each issue's JSON."""
    out = []
    for value in values:
        out += [str(value), repr(value)]
        for issue in getattr(value, "issues", ()):
            out.append(repr(issue.to_json()))
    return out


def _no_key_anywhere(texts, *keys):
    for text in texts:
        for key in keys:
            assert not Credential(key).occurs_in(text), text[:200]


def test_a_key_check_says_accepted_or_refused_and_keeps_nothing(fake, caplog):
    transport, _, made = fake
    transport.api.accepted_keys = {TEST_KEY}
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    made.append(engine)
    caplog.set_level("DEBUG")
    accepted = engine.check_credential()  # the engine's own key
    assert accepted.accepted and accepted.outcome == "accepted" and accepted.status == 200
    refused = engine.check_credential(Credential(OTHER_KEY))
    assert refused.refused and not refused.accepted and refused.reason
    # The key given was never stored: the engine's key is its own, and
    # nothing holds the other one any more.
    assert engine._credential_now().same_as(Credential(TEST_KEY))
    assert not any(c.same_as(Credential(OTHER_KEY)) for c in engine.redactor.credentials())
    sends = [s for s in transport.sends() if s.run == "key-check"]
    assert len(sends) == 2 and all(s.endpoint == "data" and s.columns == ("NAME",) for s in sends)
    assert engine.sends_in_flight == 0
    _no_key_anywhere(_texts(accepted, refused) + [r.getMessage() for r in caplog.records], TEST_KEY, OTHER_KEY)


@pytest.mark.parametrize("behavior", ["fail_final", "html", "echo_key", "malformed"])
def test_a_key_check_with_no_answer_that_says_is_unchecked_and_never_holds_the_key(fake, caplog, behavior):
    transport, _, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    made.append(engine)
    caplog.set_level("DEBUG")
    transport.inject(Fault("data", behavior))
    outcome = engine.check_credential(Credential(OTHER_KEY))
    assert outcome.outcome == "unchecked" and outcome.reason
    _no_key_anywhere(_texts(outcome) + [r.getMessage() for r in caplog.records], TEST_KEY, OTHER_KEY)


def test_a_refusal_that_repeats_the_key_says_refused_without_it(fake, caplog):
    transport, _, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    made.append(engine)
    caplog.set_level("DEBUG")
    transport.inject(Fault("data", "refuse_key"))  # the service's page repeats the URL, the key included
    outcome = engine.check_credential(Credential(OTHER_KEY))
    assert outcome.refused
    _no_key_anywhere(_texts(outcome) + [r.getMessage() for r in caplog.records], OTHER_KEY)


def test_a_cancelled_key_check_is_unchecked_at_once_and_its_send_holds_its_place(fake):
    from cendat.engine import CancelToken

    transport, _, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport, clock=VirtualClock())
    made.append(engine)
    held = transport.inject(Fault("data", "stall"))
    token = CancelToken()
    outcome = []
    checker = threading.Thread(target=lambda: outcome.append(engine.check_credential(cancel=token)), name="test-key-check")
    checker.start()
    try:
        assert held.wait_entered(WAIT)
        assert engine.sends_in_flight == 1 and "cendat-send-key-check-1" in engine.supervisor.names()
        token.cancel()
        checker.join(WAIT)
        assert outcome and outcome[0].outcome == "unchecked"
        # The send is still on the wire: it keeps its place until it returns.
        assert engine.sends_in_flight == 1
        assert "cendat-send-key-check-1" in engine.close(0.2)
    finally:
        held.lift()
        checker.join(WAIT)


def test_a_key_check_without_a_key_is_refused_with_the_reason(fake):
    transport, _, made = fake
    engine = create_engine(transport=transport)
    made.append(engine)
    with pytest.raises(CredentialError) as caught:
        engine.check_credential()
    assert caught.value.codes == ("credential.missing",)
    with pytest.raises(TypeError):
        engine.check_credential(TEST_KEY)
    assert transport.sends() == ()


def test_the_counts_of_sends_in_flight_and_the_limit_are_the_registers(fake):
    transport, _, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport, settings=EngineSettings(max_in_flight=5),
                           clock=VirtualClock())
    made.append(engine)
    assert (engine.sends_in_flight, engine.sends_limit) == (0, 5)
    held = transport.inject(Fault("metadata", "stall", times=1))
    run = engine.start(case_query("counties"))
    try:
        assert held.wait_entered(WAIT)
        assert engine.sends_in_flight == 1 == transport.wire.in_flight()  # the catalog's fetch counts
    finally:
        held.lift()
    run.result(timeout=WAIT).close()
    assert engine.sends_in_flight == 0


@pytest.mark.parametrize("name", ["counties", "micro", "two_products", "tracts_unnamed"])
def test_a_query_runs_to_its_expected_answer_previewed_then_retried(fake, name):
    from cendat.testing.world import expected_answer

    from . import acceptance as A

    transport, _, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport, clock=VirtualClock())
    made.append(engine)
    query = case_query(name)
    expected = expected_answer(transport.world, name, query)
    plan = engine.plan(query)
    failing = transport.inject(Fault("data", "fail"))
    first = engine.start(plan).result(timeout=WAIT)
    failing.lift()
    try:
        assert not first.complete and first.plan_digest == plan.digest()
        A.check_result(first, expected)
        retried = engine.retry(first).result(timeout=WAIT)
        try:
            A.check_result(retried, expected, final=True)
            A.check_trace(retried, transport.sends())
            assert retried.catalog_generation == first.catalog_generation == plan.catalog_generation == 1
        finally:
            retried.close()
    finally:
        first.close()


def test_the_outcomes_of_a_key_check_and_the_arguments_are_checked(fake):
    from cendat.engine import CancelToken, KeyCheck
    from cendat.engine.core import CoreEngine, _key_check

    assert _key_check("deadline", None).outcome == "unchecked"
    raised = _key_check("raised", ValueError("text that is not shown"))
    assert raised.outcome == "unchecked" and "ValueError" in raised.reason and "not shown" not in raised.reason
    with pytest.raises(ValueError):
        KeyCheck("maybe")
    transport, _, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    made.append(engine)
    token = CancelToken()
    token.cancel()
    assert engine.check_credential(cancel=token).outcome == "unchecked"
    assert [s for s in transport.sends() if s.run == "key-check"] == []  # cancelled before it was sent
    for bad in ({"supervisor": object()}, {"closes": (1,)}):
        with pytest.raises(TypeError):
            CoreEngine(engine._metadata, engine.catalog, transport, **bad)


def test_facts_of_the_wrong_shape_are_refused():
    from cendat.contracts import LevelRecord
    from cendat.engine.metadata import TargetFacts

    level = LevelRecord(product=ACS5_2023, level=COUNTY)
    assert TargetFacts(columns=(), level=level, listing_columns={"state": "GEO_ID"}).listing_column("state") == "GEO_ID"
    assert TargetFacts(columns=(), level=level).listing_column("state") == "NAME"
    with pytest.raises(TypeError):
        TargetFacts(columns=(), level=level, listing_columns=(("state", ""),))
    with pytest.raises(TypeError):
        TargetFacts(columns=(), level=level, microdata="yes")


def test_the_scenario_catalog_lists_a_product_without_identifiers_by_a_variable_it_has():
    from cendat.contracts import MetadataUnavailableError, ProductRecord, VariableRecord
    from cendat.testing import Scenario, county_case
    from cendat.testing.catalog import ScenarioCatalog

    case = county_case({"10": ["001"]})
    product = case.query.targets[0].product
    records = (ProductRecord.make(ref=product, title="t"),)
    named = ScenarioCatalog(Scenario(case, products=records, variables=(
        VariableRecord(product=product, name="B2", label="b"), VariableRecord(product=product, name="A1", label="a"))))
    assert named.listing_column(product, COUNTY) == "A1"
    empty = ScenarioCatalog(Scenario(case, products=records))
    with pytest.raises(MetadataUnavailableError):
        empty.listing_column(product, COUNTY)


def test_a_key_check_that_outlives_its_timeout_is_unchecked_and_leaves_nothing_in_flight(fake):
    transport, clock, made = fake
    engine = create_engine(Credential(TEST_KEY), transport=transport, clock=clock)  # the transport's virtual clock
    made.append(engine)
    held = transport.inject(Fault("data", "stall"))
    outcome = []
    checker = threading.Thread(target=lambda: outcome.append(engine.check_credential(timeout=4.0)), name="test-key-check")
    checker.start()
    try:
        assert held.wait_entered(WAIT)
        assert engine.sends_in_flight == 1
        clock.advance(5.0)  # past the check's timeout, on the engine's and the transport's clock
        checker.join(WAIT)
        assert not checker.is_alive()
        assert outcome[0].outcome == "unchecked" and "timed out" in outcome[0].reason
        # The transport is held to the same deadline: the send leaves the
        # register without the hold being lifted.
        assert engine.supervisor.wait_until(lambda state, activities: not any(a.kind == "send" for a in activities), WAIT)
        assert engine.sends_in_flight == 0 and transport.wire.in_flight() == 0
    finally:
        held.lift()
        checker.join(WAIT)
    with pytest.raises(TypeError):
        engine.check_credential(timeout=0)
