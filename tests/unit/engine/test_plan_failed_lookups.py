"""A preview whose lookups fail says so.

A query whose plan needs a listing of places (the tracts within every
county of every state) is previewed while that listing cannot be read. The
plan keeps meaning "what could be planned": its counts are not guesses.
Each lookup that ended as a failure is a ``plan.lookup_failed`` warning of
the plan, in the lookups' order, naming the level listed, its parents, the
cause in a user's words and how many times it was tried, and
``summary().lookups_failed`` counts them. A key the service refused, or
demanded when the engine holds none, is not a warning: ``plan()`` raises
``CredentialError``. A run of the same query ends exactly as before; the
plan it was made from carries the same warnings.

The service is the test kit's fake one; nothing here touches a network,
and nothing depends on thread timing (the clock is virtual)."""

import dataclasses
import json
import threading

import pytest

from cendat.contracts import CredentialError, FailureRecord, Plan, PlanReady
from cendat.contracts import errors as E
from cendat.engine import Credential, create_engine
from cendat.engine import planner as P
from cendat.engine.clock import VirtualClock
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import MetadataService
from cendat.testing.fake_api import HttpResponse
from cendat.testing.transport import FakeTransport
from cendat.testing.world import ACS5_2023, World

DATA_PATH = "/data/2023/acs/acs5"
POP = "B01001_001E"
WAIT = 30.0
#: The key the fake service accepts where a test refuses the test kit's.
GOOD_KEY = "fedcba9876543210fedcba9876543210"
#: The test kit's key and its first and last characters: no text may hold any.
PIECES = (TEST_KEY, TEST_KEY[:12], TEST_KEY[-12:])
EVERYWHERE = {"state": "*", "county": "*"}
#: What every such warning ends with.
NOT_COUNTED = "The requests for the places it would have listed are not counted in this plan."

#: Each way the listing of states fails: the response served, the cause
#: the warning gives, the tries it names, and whether trying again may help.
CASES = {
    "503": (HttpResponse(status=503, body=b"Service Unavailable"),
            "the service answered an error (HTTP 503)", "after 4 tries", True),
    "400": (HttpResponse(status=400, body=b"error: unknown/unsupported geography hierarchy"),
            "the service answered an error (HTTP 400)", "after 1 try", True),
    "html": (HttpResponse(status=200, headers=(("Content-Type", "text/html"),), body=b"<html><body>Sorry</body></html>"),
             "the reply was not usable (HTTP 200)", "after 4 tries", True),
}


class Service:
    """The fake service, its transport and clock, and the engines made on
    them (closed by the fixture)."""

    def __init__(self):
        self.clock = VirtualClock()
        self.api = MetadataService(World())
        self.transport = FakeTransport(self.api, clock=self.clock)
        self.engines = []

    def engine(self, credential=Credential(TEST_KEY), **options):
        engine = create_engine(credential, transport=self.transport, clock=self.clock, **options)
        self.engines.append(engine)
        return engine


@pytest.fixture
def service():
    made = Service()
    yield made
    made.transport.lift_all()
    for engine in made.engines:
        engine.close(5)


def tracts(engine, within=EVERYWHERE, years=2023):
    """The query for the tracts ``within`` in ``years``, on ``engine``."""
    with CenDatHelper(years, engine=engine, reporter=None) as h:
        h.set_products("acs/acs5").set_geos("140").set_variables(POP)
        return h.query(within)


def texts_of_plan(plan):
    return [repr(plan), json.dumps(plan.to_json()), *(w.message for w in plan.warnings),
            *(repr(w) for w in plan.warnings), repr(plan.summary())]


def assert_no_key(*texts):
    for text in texts:
        for piece in PIECES:
            assert piece not in text, "a text holds the key"


def states_warning(cause, tries):
    return f"The list of 'state' places in acs/acs5@2023 could not be read {tries}: {cause}. {NOT_COUNTED}"


# --------------------------------------------------------------------------
# A preview
# --------------------------------------------------------------------------


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_lookup_that_failed_is_a_warning_of_the_preview(service, case):
    response, cause, tries, retryable = CASES[case]
    service.api.serve(DATA_PATH, response)
    engine = service.engine()
    plan = engine.plan(tracts(engine))
    assert [w.code for w in plan.warnings] == ["plan.lookup_failed"]
    (warning,) = plan.warnings
    assert warning.message == states_warning(cause, tries)
    assert str(warning.product) == "acs/acs5@2023" and warning.retryable is retryable
    assert warning.status == (503 if case == "503" else 400 if case == "400" else 200)
    summary = plan.summary()
    assert summary.lookups_failed == 1 and summary.warnings == 1
    # The counts keep meaning what could be planned: nothing.
    assert plan.partitions == () and plan.work == ()
    assert (summary.requests_exact, summary.requests_estimated, summary.data_requests) == (0, 0, 0)
    assert summary.lookups_sent == int(tries.split()[1])
    assert_no_key(*texts_of_plan(plan))
    again = Plan.from_json(plan.to_json())
    assert again == plan and again.summary() == summary
    assert Plan.from_json(json.dumps(plan.to_json())) == plan


def test_a_listing_answered_with_no_content_is_an_empty_listing_as_a_run_reads_it(service):
    # HTTP 204 is the service saying the listing has nothing in it: an
    # empty listing, not a failure, in a run as in a preview.
    service.api.serve(DATA_PATH, HttpResponse(status=204))
    engine = service.engine()
    query = tracts(engine)
    plan = engine.plan(query)
    assert plan.warnings == () and plan.summary().lookups_failed == 0 and plan.work == ()
    result = engine.start(query).result(timeout=WAIT)
    try:
        assert result.failures == () and result.complete
    finally:
        result.close()


def test_two_lookups_of_which_one_failed(service):
    # Each year lists its states; those of 2022 cannot be listed.
    service.api.serve("/data/2022/acs/acs5", HttpResponse(status=503, body=b"Service Unavailable"))
    engine = service.engine()
    plan = engine.plan(tracts(engine, years=[2022, 2023]))
    alone = engine.plan(tracts(engine, years=2023))
    states = sorted({p[0] for p in World().places(ACS5_2023, "state")})
    assert alone.summary().data_requests == len(states) > 0 and alone.warnings == ()
    assert plan.summary().data_requests == alone.summary().data_requests
    assert plan.estimates == alone.estimates
    assert [w.message for w in plan.warnings] == [
        "The list of 'state' places in acs/acs5@2022 could not be read after 4 tries: the service answered an error "
        f"(HTTP 503). {NOT_COUNTED}"]
    assert plan.summary().lookups_failed == 1 and plan.summary().warnings == 1
    assert Plan.from_json(plan.to_json()) == plan


def test_every_failed_lookup_is_a_warning_in_the_lookups_order(service):
    for year in (2022, 2023):
        service.api.serve(f"/data/{year}/acs/acs5", HttpResponse(status=400, body=b"error: no"))
    engine = service.engine()
    plan = engine.plan(tracts(engine, years=[2022, 2023]))
    lookups = [s.vintage for s in service.transport.sends() if s.kind == "lookup"]
    assert sorted(lookups) == [2022, 2023]
    assert [w.message.split(" could not")[0] for w in plan.warnings] == [
        f"The list of 'state' places in acs/acs5@{year}" for year in lookups]
    assert plan.summary().lookups_failed == 2 and plan.work == ()


def test_a_failed_listing_under_parents_names_them(service):
    # The fake service's products list every level under wildcards, so a
    # listing under named parents is pinned on the warning's maker.
    from cendat.engine.resolve import _lookup_warning

    engine = service.engine()
    target = tracts(engine).targets[0]
    work = P.lookup_work(7, target, (("state", "44"), ("county", "003")), "tract")
    failure = FailureRecord(stage="discovery", kind="lookup_failed", reason="The lookup failed: connection_error.",
                            attempts=1, retryable=True, cause="connection_error", work_id=work.id)
    warning = _lookup_warning(work, failure)
    assert warning.message == ("The list of 'tract' places under state '44', county '003' in acs/acs5@2023 could not "
                               f"be read after 1 try: no reply came from the service. {NOT_COUNTED}")
    assert warning.code == "plan.lookup_failed" and warning.product == ACS5_2023 and warning.status is None


@pytest.mark.parametrize("kind, cause, status, said", [
    pytest.param("lookup_failed", "redirect", 301,
                 "the service answered with a redirect (HTTP 301), which is not followed", id="redirect"),
    pytest.param("lookup_failed", "certificate_unverified", None, "the service's certificate could not be verified",
                 id="certificate"),
    pytest.param("lookup_failed", "schema_mismatch", 200, "the reply was not usable (HTTP 200)", id="schema-mismatch"),
    pytest.param("credential_echo", None, 200, "the reply was not usable: it repeated the API key", id="repeated-key"),
    pytest.param("lookup_failed", "unexpected_status", 418, "the service answered an error (HTTP 418)", id="418"),
    pytest.param("lookup_failed", "connection_error", None, "no reply came from the service", id="no-reply"),
    pytest.param("lookup_failed", None, None, "the request failed", id="unknown"),
])
def test_each_cause_in_a_user_s_words(service, kind, cause, status, said):
    from cendat.engine.resolve import _lookup_warning

    engine = service.engine()
    work = P.lookup_work(1, tracts(engine).targets[0], (), "state")
    failure = FailureRecord(stage="discovery", kind=kind, reason="x", status=status, attempts=2, cause=cause,
                            work_id=work.id)
    assert _lookup_warning(work, failure).message == (
        f"The list of 'state' places in acs/acs5@2023 could not be read after 2 tries: {said}. {NOT_COUNTED}")


def test_the_preview_s_plan_ready_event_carries_the_warnings(service):
    service.api.serve(DATA_PATH, HttpResponse(status=503, body=b"Service Unavailable"))
    engine = service.engine()
    seen = []
    ready = threading.Event()

    def on_event(event):
        if isinstance(event, PlanReady):
            seen.append(event)
            ready.set()

    plan = engine.plan(tracts(engine), on_event=on_event)
    assert ready.wait(WAIT), "no PlanReady event"
    (event,) = seen
    assert event.warnings == plan.warnings and [w.code for w in event.warnings] == ["plan.lookup_failed"]
    assert (event.work, event.requests_exact, event.requests_estimated) == (0, 0, 0)


# --------------------------------------------------------------------------
# A key that does not work raises
# --------------------------------------------------------------------------


def test_a_key_refused_while_the_preview_lists_raises_credential_error(service):
    service.api.accepted_keys = frozenset({GOOD_KEY})
    engine = service.engine()
    with pytest.raises(CredentialError) as caught:
        engine.plan(tracts(engine))
    error = caught.value
    assert error.codes == ("credential.invalid",) and error.issues[0].field == "key"
    assert str(error) == "The API refused the key while listing codes for the plan."
    assert_no_key(str(error), repr(error), *(repr(i) for i in error.issues))
    # The engine stays usable: a key the service accepts makes the plan.
    engine.set_credential(Credential(GOOD_KEY))
    assert engine.plan(tracts(engine)).summary().data_requests > 0


def test_a_key_demanded_while_the_preview_lists_none_held_raises_credential_error(service):
    engine = service.engine(None, requires_key=False)
    with pytest.raises(CredentialError) as caught:
        engine.plan(tracts(engine))
    error = caught.value
    assert error.codes == ("credential.missing",) and error.issues[0].field == "key"
    assert str(error) == "Listing codes for the plan sends a data request, which needs an API key; none is set."


def test_a_preview_that_needs_no_listing_is_unchanged_by_a_refused_key(service):
    service.api.accepted_keys = frozenset({GOOD_KEY})
    engine = service.engine()
    plan = engine.plan(tracts(engine, {"state": "10", "county": "001"}))
    assert plan.warnings == () and plan.summary().lookups_failed == 0 and plan.summary().data_requests == 1


# --------------------------------------------------------------------------
# A run of the same query
# --------------------------------------------------------------------------


def record_of(result):
    """What a run's record says, field by field (as it said before a plan
    warned of its failed lookups)."""
    return {
        "failures": [(f.stage, f.kind, f.cause, f.status, f.attempts, f.retryable, f.reason, f.work_id, f.url, f.params)
                     for f in result.failures],
        "summary": dataclasses.asdict(result.coverage.summary()),
        "eligibility": (result.retry_eligibility().answer, result.retry_eligibility().outstanding,
                        [(d.answer, d.reason) for d in result.retry_eligibility().discoveries]),
        "notices": result.notices,
        "complete": (result.complete, result.data_complete),
        "rows": [s.n_rows for s in result.sets],
        "discoveries": [(d.outcome, d.prefix, d.listed, d.work, d.reason) for d in result.coverage.discoveries],
    }


def expected_record(kind_cause, status, attempts, reason, retryable=True, answer="yes", why="lookup_failed"):
    return {
        "failures": [("discovery", "lookup_failed", kind_cause, status, attempts, retryable, reason, "w000001",
                      "https://api.census.gov/data/2023/acs/acs5", (("for", "state:*"), ("get", "NAME")))],
        "summary": {"partitions": 0, "answered": 0, "empty": 0, "unresolved": 0, "split": 0, "geometry_unresolved": 0,
                    "rows": 0, "rows_without_geometry": 0, "work": 1, "attempts": attempts, "work_unresolved": 1,
                    "complete": False, "data_complete": False, "outstanding": 1, "discoveries_owed": 1},
        "eligibility": (answer, True, [(answer, why)]),
        "notices": (),
        "complete": (False, False),
        "rows": [0],
        "discoveries": [("failed", (), "state", "w000001", "lookup_failed")],
    }


RUN_RECORDS = {
    "503": expected_record("server_error", 503, 4, "The lookup failed: server_error."),
    "400": expected_record("error_object", 400, 1, "The lookup failed: error_object."),
    "html": expected_record("malformed_reply", 200, 4,
                            "The lookup's reply was refused: HTTP 200: The reply is not the JSON the request expects."),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_run_whose_lookup_failed_ends_as_before(service, case):
    service.api.serve(DATA_PATH, CASES[case][0])
    engine = service.engine()
    run = engine.start(tracts(engine))
    result = run.result(timeout=WAIT)
    try:
        assert record_of(result) == RUN_RECORDS[case]
    finally:
        result.close()


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_plan_of_a_run_whose_lookup_failed_carries_the_warning(service, case):
    response, cause, tries, _ = CASES[case]
    service.api.serve(DATA_PATH, response)
    engine = service.engine()
    query = tracts(engine)
    preview = engine.plan(query)
    run = engine.start(query)
    result = run.result(timeout=WAIT)
    try:
        assert [w.message for w in run.plan().warnings] == [states_warning(cause, tries)]
        assert run.plan().warnings == preview.warnings and run.plan().summary().lookups_failed == 1
    finally:
        result.close()


def test_a_run_whose_key_was_refused_while_listing_ends_as_before_and_its_plan_says_so(service):
    service.api.accepted_keys = frozenset({GOOD_KEY})
    engine = service.engine()
    run = engine.start(tracts(engine))
    result = run.result(timeout=WAIT)
    try:
        assert record_of(result) == expected_record("invalid_key", 302, 1, "The lookup failed: invalid_key.",
                                                    retryable=False, answer="after_new_key", why="invalid_key")
        # A run does not raise for its key: its plan warns of the listing.
        assert [w.message for w in run.plan().warnings] == [states_warning("the API refused the key", "after 1 try")]
        assert_no_key(*texts_of_plan(run.plan()))
    finally:
        result.close()


@pytest.mark.parametrize("case", sorted(CASES))
def test_an_incomplete_result_whose_only_loss_is_a_listing_says_so(service, case):
    service.api.serve(DATA_PATH, CASES[case][0])
    engine = service.engine()
    result = engine.start(tracts(engine)).result(timeout=WAIT)
    try:
        for geometry in (True, False):
            with pytest.raises(E.IncompleteResultError) as caught:
                result.raise_for_incomplete(geometry=geometry)
            assert str(caught.value) == "The result is incomplete: 1 listing(s) of places that could not be read."
    finally:
        result.close()


def test_an_incomplete_result_names_partitions_and_listings_together(service):
    # The states of 2022 cannot be listed, and the tracts of state 44 in
    # 2023 cannot be fetched.
    service.api.serve("/data/2022/acs/acs5", HttpResponse(status=400, body=b"error: no"))
    service.api.serve(DATA_PATH, HttpResponse(status=400, body=b"error: no"),
                      params={"get": POP, "for": "tract:*", "in": "state:44 county:*"})
    engine = service.engine()
    result = engine.start(tracts(engine, years=[2022, 2023])).result(timeout=WAIT)
    try:
        summary = result.coverage.summary()
        assert summary.unresolved == 1 and summary.discoveries_owed == 1
        with pytest.raises(E.IncompleteResultError) as caught:
            result.raise_for_incomplete()
        assert str(caught.value) == ("The result is incomplete: 1 partition(s) without data, 1 listing(s) of places "
                                     "that could not be read.")
    finally:
        result.close()


def test_check_sends_nothing_and_is_unchanged(service):
    service.api.serve(DATA_PATH, HttpResponse(status=503, body=b"Service Unavailable"))
    engine = service.engine()
    query = tracts(engine)
    before = len(service.transport.sends())
    assert engine.check(query) == ()
    assert [s for s in service.transport.sends()[before:] if s.keyed] == []


def counties_with_boundaries(engine):
    with CenDatHelper(2023, engine=engine, reporter=None) as h:
        h.set_products("acs/acs5").set_geos("050").set_variables(POP)
        return h.query({"state": "10"}, include_geometry=True)


@pytest.mark.parametrize("kind", ["lookup", "data", "geometry"])
@pytest.mark.parametrize("behavior", ["fail", "fail_final", "html", "echo_key"])
def test_no_ordinary_failure_leaves_an_incomplete_result_saying_only_that_something_is_missing(service, kind, behavior):
    from cendat.testing.harness import Fault

    engine = service.engine()
    query = tracts(engine) if kind == "lookup" else counties_with_boundaries(engine)
    service.transport.inject(Fault(kind, behavior))
    result = engine.start(query).result(timeout=WAIT)
    try:
        assert not result.complete
        for geometry in (True, False):
            if not geometry and result.data_complete:
                continue
            with pytest.raises(E.IncompleteResultError) as caught:
                result.raise_for_incomplete(geometry=geometry)
            message = str(caught.value)
            assert message.startswith("The result is incomplete: ") and "something is missing" not in message
    finally:
        result.close()


def test_a_listing_whose_reply_repeated_the_key_is_a_warning_without_the_key(service):
    from cendat.testing.harness import Fault

    engine = service.engine()
    service.transport.inject(Fault("lookup", "echo_key"))
    plan = engine.plan(tracts(engine))
    assert [w.code for w in plan.warnings] == ["plan.lookup_failed"]
    assert plan.warnings[0].message == states_warning("the reply was not usable: it repeated the API key", "after 1 try")
    assert_no_key(*texts_of_plan(plan))


def test_a_refusal_injected_at_the_listing_raises_from_the_preview(service):
    from cendat.testing.harness import Fault

    engine = service.engine()
    service.transport.inject(Fault("lookup", "refuse_key"))
    with pytest.raises(CredentialError) as caught:
        engine.plan(tracts(engine))
    assert caught.value.codes == ("credential.invalid",)


#: The keys of a plan's stored form, as they were before a plan could warn
#: of a failed lookup: the count of such warnings is derived, never stored.
STORED_KEYS = {"schema", "query", "query_digest", "catalog_generation", "policy", "capability_version", "intents",
               "columns", "partitions", "work", "warnings", "estimates", "lookups_sent", "resolve_sends"}


def test_the_stored_form_of_a_plan_is_unchanged(service):
    engine = service.engine()
    read = engine.plan(tracts(engine))
    service.api.serve(DATA_PATH, HttpResponse(status=503, body=b"Service Unavailable"))
    failed = engine.plan(tracts(engine))
    for plan in (read, failed):
        document = plan.to_json()
        assert set(document) == STORED_KEYS and document["schema"] == 2
        assert "lookups_failed" not in json.dumps(document)
    assert read.summary().lookups_failed == 0 and failed.summary().lookups_failed == 1
