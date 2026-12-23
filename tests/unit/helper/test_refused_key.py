"""A key the service refuses, or a key it demands when none is loaded: what
each entry point of the helper does.

``get_data`` raises ``CredentialError`` whatever ``strict`` is (a key that
does not work is an error in the request, not data that is missing), with
the result so far on the exception. ``start`` hands back a run whose result
holds the refusal as a failure, as every run does. Planning sends a keyed
request only to list a parent's codes, and raises ``CredentialError`` when
that listing meets the refusal; the listings of products, levels, groups
and variables send none.

The service of these tests is the test kit's fake one: it refuses a key it
does not know, and demands one when a data request carries none, as the
live service does (an HTTP 302 to its key page)."""

import io
import logging

import pytest

from cendat.contracts import CredentialError, IncompleteResultError, Result
from cendat.engine import Credential, KeyCheck, create_engine, load_result
from cendat.helper import CenDatHelper
from cendat.report import LINE_LIMIT, ConsoleReporter
from cendat.testing import TEST_KEY
from cendat.testing.fake_api import key_refusal
from cendat.testing.world import ACS5_2023, World

from .conftest import WAIT

POP = "B01001_001E"
#: The key the fake service accepts in these tests; the test kit's key is
#: the one it refuses.
GOOD_KEY = "fedcba9876543210fedcba9876543210"
#: The test kit's key and its first characters: no text may hold either.
PIECES = (TEST_KEY, TEST_KEY[:12], TEST_KEY[-12:])
STRICT = ("all", "data", "none")
DATA_PATH = "/data/2023/acs/acs5"
#: What every such error says to do, after which case it is and how much
#: was not fetched.
REMEDY = "Load a key the API accepts with load_key(...) and run again; what did arrive is on this error's .result."


def texts_of(error):
    out = [str(error), repr(error)]
    for issue in getattr(error, "issues", ()):
        out += [issue.message, str(issue.value), repr(issue.path), repr(issue)]
    return out


def assert_no_key(*texts):
    for text in texts:
        for piece in PIECES:
            assert piece not in text, "a text holds the key"


def assert_message(error, start):
    """The error's one message: which case, how much, what to do; short
    enough for one line of the console reporter."""
    message = str(error)
    assert message.startswith(start) and message.endswith(" " + REMEDY)
    assert len(message) < LINE_LIMIT


def counties(h, states=("10", "44")):
    h.set_products(ACS5_2023).set_geos("050").set_variables(POP)
    return {"state": list(states)}


@pytest.fixture
def refusing(owned):
    """The fake service, refusing every key but ``GOOD_KEY``."""
    owned.api.accepted_keys = frozenset({GOOD_KEY})
    return owned


@pytest.fixture
def keyless(owned):
    """An engine that sends data requests without a key (one that does not
    insist on a key before it starts), over the fake service; the caller's,
    passed to the helper."""
    engine = create_engine(None, transport=owned.transport, clock=owned.clock, requires_key=False)
    owned.engines.append(engine)
    return engine


# --------------------------------------------------------------------------
# get_data raises CredentialError under every strict
# --------------------------------------------------------------------------


@pytest.mark.parametrize("strict", STRICT)
def test_get_data_raises_credential_error_for_a_refused_key_under_every_strict(refusing, strict):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        within = counties(h)
        with pytest.raises(CredentialError) as caught:
            h.get_data(within=within, strict=strict)
        error = caught.value
        assert not isinstance(error, IncompleteResultError)
        assert error.codes == ("credential.invalid",) and error.issues[0].field == "key"
        assert_message(error, "The Census API refused the API key: nothing was fetched (2 parts of the request).")
        result = error.result
        assert isinstance(result, Result) and not result.data_complete
        assert {f["kind"] for f in result.failures} == {"invalid_key", "not_attempted"}
        assert_no_key(*texts_of(error), repr(result), *(repr(dict(f)) for f in result.failures))
        result.close()


@pytest.mark.parametrize("strict", STRICT)
def test_get_data_raises_credential_error_when_the_service_demands_a_key_none_is_loaded(owned, keyless, strict):
    with CenDatHelper(2023, engine=keyless, reporter=None) as h:
        within = counties(h)
        with pytest.raises(CredentialError) as caught:
            h.get_data(within=within, strict=strict)
        error = caught.value
        assert error.codes == ("credential.missing",) and error.issues[0].field == "key"
        assert_message(error, "The Census API requires an API key and none is loaded: nothing was fetched "
                              "(2 parts of the request).")
        assert not error.result.data_complete
        error.result.close()


def test_an_engine_passed_in_with_its_own_key_reports_a_refusal_as_a_refused_key(refusing):
    # The key is the engine's, set on it directly; the helper was given none.
    engine = refusing.engine(Credential(TEST_KEY))
    with CenDatHelper(2023, engine=engine, reporter=None) as h:
        within = counties(h)
        with pytest.raises(CredentialError) as caught:
            h.get_data(within=within, strict="none")
        assert caught.value.codes == ("credential.invalid",)
        assert_message(caught.value, "The Census API refused the API key: ")
        assert_no_key(*texts_of(caught.value))
        caught.value.result.close()


def test_an_engine_made_keyless_on_purpose_reports_the_demand_as_a_missing_key(owned, keyless):
    # The helper was given a key, then cleared it: the engine holds none.
    with CenDatHelper(2023, TEST_KEY, engine=keyless, reporter=None) as h:
        h.clear_key()
        within = counties(h)
        with pytest.raises(CredentialError) as caught:
            h.get_data(within=within)
        assert caught.value.codes == ("credential.missing",)
        assert_message(caught.value, "The Census API requires an API key and none is loaded: ")
        caught.value.result.close()


def test_a_refusal_while_listing_a_parents_codes_raises_too(refusing):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        h.set_products(ACS5_2023).set_geos("140").set_variables(POP)
        with pytest.raises(CredentialError) as caught:
            h.get_data(within={"state": "*", "county": "*"}, strict="none")
        error = caught.value
        assert error.codes == ("credential.invalid",)
        assert [(f.stage, f.kind, f.cause) for f in error.result.failures] == [("discovery", "lookup_failed", "invalid_key")]
        assert_message(error, "The Census API refused the API key: nothing was fetched, and 1 listing of places it "
                              "needs could not be read.")
        error.result.close()


def test_a_run_whose_key_stopped_working_part_way_keeps_what_arrived_and_retries_to_complete(owned, tmp_path):
    # The service answers the first two states, then refuses the key.
    owned.api.serve(DATA_PATH, key_refusal(f"https://api.census.gov{DATA_PATH}"),
                    params={"get": POP, "for": "county:*", "in": "state:72"})
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        within = counties(h, ("10", "44", "72"))
        with pytest.raises(CredentialError) as caught:
            h.get_data(within=within, max_workers=1)
        error = caught.value
        assert error.codes == ("credential.invalid",)
        partial_rows = error.result.sets[0].n_rows
        assert_message(error, f"The Census API refused the API key: 1 of the 3 parts of the request was not fetched "
                              f"({partial_rows} rows arrived).")
        partial = error.result
        arrived = partial.sets[0].n_rows
        assert arrived > 0 and not partial.data_complete
        partial.save(tmp_path / "partial")
        partial.close()
        with load_result(tmp_path / "partial") as loaded:
            assert loaded.sets[0].n_rows == arrived and not loaded.data_complete
            # A working key, and the service that accepts only it.
            owned.api.serve(DATA_PATH, None, params={"get": POP, "for": "county:*", "in": "state:72"})
            owned.api.accepted_keys = frozenset({GOOD_KEY})
            h.load_key(GOOD_KEY)
            retried = h.engine.retry(loaded).result(timeout=WAIT)
        try:
            assert retried.complete and retried.data_complete and retried.failures == ()
            expected = [p for p in World().places(ACS5_2023, "county") if p[0] in ("10", "44", "72")]
            assert sum(s.n_rows for s in retried.sets) == len(expected) > arrived
        finally:
            retried.close()


def test_a_complete_run_is_unchanged(owned):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        for strict in STRICT:
            h.get_data(within=counties(h), strict=strict).close()


def test_other_missing_data_still_follows_strict(owned):
    from cendat.testing.harness import Fault

    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        within = counties(h)
        owned.transport.inject(Fault("data", "fail_final"))
        with pytest.raises(IncompleteResultError) as caught:
            h.get_data(within=within)
        caught.value.result.close()
        h.get_data(within=within, strict="none").close()


# --------------------------------------------------------------------------
# The other entry points are unchanged
# --------------------------------------------------------------------------


def test_start_returns_a_run_whose_result_holds_the_refusal(refusing):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        run = h.start(within=counties(h))
        result = run.result(timeout=WAIT)
        assert not result.data_complete
        assert {f["kind"] for f in result.failures} == {"invalid_key", "not_attempted"}
        result.close()


def test_start_with_no_key_and_a_service_that_demands_one_returns_the_same(owned, keyless):
    with CenDatHelper(2023, engine=keyless, reporter=None) as h:
        result = h.start(within=counties(h)).result(timeout=WAIT)
        assert {f["kind"] for f in result.failures} == {"invalid_key", "not_attempted"}
        result.close()


def test_plan_listings_and_codes_with_a_refused_key(refusing):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        assert len(h.list_products()) > 0
        within = counties(h)
        assert len(h.list_geos()) == 3 and len(h.list_variables()) > 0 and len(h.list_groups()) > 0
        # A plan that sends nothing keyed is made as before.
        assert h.plan(within=within).summary().data_requests == 2
        # Listing codes sends a keyed request: the refusal is raised.
        with pytest.raises(CredentialError) as caught:
            h.codes("040")
        assert caught.value.codes == ("credential.invalid",)
        assert_no_key(*texts_of(caught.value))
        # A plan whose lookup is refused raises: nothing planned under a
        # refused key can be believed, and the remedy is the user's.
        h.set_geos("140")
        with pytest.raises(CredentialError) as caught:
            h.plan(within={"state": "*", "county": "*"})
        assert caught.value.codes == ("credential.invalid",) and caught.value.issues[0].field == "key"
        assert str(caught.value) == "The API refused the key while listing codes for the plan."
        assert_no_key(*texts_of(caught.value))
        check = h.engine.check_credential()
        assert isinstance(check, KeyCheck) and check.refused


def test_plan_listings_and_codes_when_the_service_demands_a_key_none_is_loaded(owned, keyless):
    with CenDatHelper(2023, engine=keyless, reporter=None) as h:
        within = counties(h)
        assert len(h.list_geos()) == 3
        assert h.plan(within=within).summary().data_requests == 2
        with pytest.raises(CredentialError) as caught:
            h.codes("040")
        assert caught.value.codes == ("credential.missing",)
        # A plan whose lookup the service refuses for want of a key raises.
        h.set_geos("140")
        with pytest.raises(CredentialError) as caught:
            h.plan(within={"state": "*", "county": "*"})
        assert caught.value.codes == ("credential.missing",) and caught.value.issues[0].field == "key"
        assert str(caught.value) == ("Listing codes for the plan sends a data request, which needs an API key; "
                                     "none is set.")
        with pytest.raises(CredentialError) as caught:
            keyless.check_credential()
        assert caught.value.codes == ("credential.missing",)


def test_an_engine_that_insists_on_a_key_refuses_every_run_at_once_without_one(owned):
    with CenDatHelper(2023, reporter=None) as h:
        within = counties(h)
        for call in (lambda: h.get_data(within=within, strict="none"), lambda: h.start(within=within),
                     lambda: h.plan(within=within)):
            with pytest.raises(CredentialError) as caught:
                call()
            assert caught.value.codes == ("credential.missing",)
        assert owned.data_sends() == []


# --------------------------------------------------------------------------
# What the reporter and the logger say
# --------------------------------------------------------------------------


#: What the console reporter writes for a run whose key the service
#: refused, and for one where it demanded a key none was held: the same
#: lines, since nothing the run reports says which. With ``verbose=True``
#: the refused request has a line of its own. None holds the key, and none
#: says the run was complete.
LINES = [
    "Requesting from acs/acs5@2023, at county (050), 1 variable, within {'state': ['10', '44']}.",
    "  Phase: resolving",
    "  Phase: planning",
    "  Planned 2 requests.",
    "  Phase: executing",
    "  Phase: finishing",
    "Finished: incomplete. 0 rows; 2 parts of the query without data; 2 requests failed.",
]
VERBOSE_LINES = LINES[:5] + ["    w000001 attempt 1: refused, status 302"] + LINES[5:]


def report_of(h, verbose):
    with pytest.raises(CredentialError) as caught:
        h.get_data(within=counties(h), strict="none", verbose=verbose)
    caught.value.result.close()
    return caught.value


@pytest.mark.parametrize("verbose", [False, True], ids=["plain", "verbose"])
def test_the_reporters_lines_for_a_refused_key(refusing, caplog, verbose):
    out = io.StringIO()
    with caplog.at_level(logging.DEBUG, logger="cendat"):
        with CenDatHelper(2023, TEST_KEY, reporter=ConsoleReporter(out)) as h:
            error = report_of(h, verbose)
    assert out.getvalue().splitlines() == (VERBOSE_LINES if verbose else LINES)
    assert error.codes == ("credential.invalid",)
    assert_no_key(out.getvalue(), caplog.text)


@pytest.mark.parametrize("verbose", [False, True], ids=["plain", "verbose"])
def test_the_reporters_lines_when_the_service_demands_a_key(owned, keyless, caplog, verbose):
    out = io.StringIO()
    with caplog.at_level(logging.DEBUG, logger="cendat"):
        with CenDatHelper(2023, engine=keyless, reporter=ConsoleReporter(out)) as h:
            error = report_of(h, verbose)
    assert out.getvalue().splitlines() == (VERBOSE_LINES if verbose else LINES)
    assert error.codes == ("credential.missing",)
    assert_no_key(out.getvalue(), caplog.text)
