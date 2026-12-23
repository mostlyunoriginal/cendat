"""The helper's preview of a query whose listing of places could not be
read: the plan warns of each listing (``plan.lookup_failed``), counts only
what could be planned, and says how many listings failed in
``summary().lookups_failed``. A plan of nothing is never returned without
a word. The service is the test kit's fake one."""

import json

import pytest

from cendat.contracts import Plan
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY
from cendat.testing.fake_api import HttpResponse
from cendat.testing.world import ACS5_2023

POP = "B01001_001E"
DATA_PATH = "/data/2023/acs/acs5"
EVERYWHERE = {"state": "*", "county": "*"}
PIECES = (TEST_KEY, TEST_KEY[:12], TEST_KEY[-12:])
NOT_COUNTED = "The requests for the places it would have listed are not counted in this plan."

CASES = {
    "503": (HttpResponse(status=503, body=b"Service Unavailable"), "the service answered an error (HTTP 503)", 4),
    "400": (HttpResponse(status=400, body=b"error: unknown/unsupported geography hierarchy"),
            "the service answered an error (HTTP 400)", 1),
    "html": (HttpResponse(status=200, headers=(("Content-Type", "text/html"),), body=b"<html><body>Sorry</body></html>"),
             "the reply was not usable (HTTP 200)", 4),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_helper_s_preview_warns_of_a_listing_it_could_not_read(owned, case):
    response, cause, tries = CASES[case]
    owned.api.serve(DATA_PATH, response)
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        h.set_products(ACS5_2023).set_geos("140").set_variables(POP)
        plan = h.plan(within=EVERYWHERE)
    assert [(w.code, w.message) for w in plan.warnings] == [(
        "plan.lookup_failed",
        f"The list of 'state' places in acs/acs5@2023 could not be read after {tries} {'try' if tries == 1 else 'tries'}: "
        f"{cause}. {NOT_COUNTED}")]
    summary = plan.summary()
    assert (summary.lookups_failed, summary.warnings, summary.data_requests, summary.requests_exact,
            summary.requests_estimated, summary.lookups_sent) == (1, 1, 0, 0, 0, tries)
    for text in (repr(plan), json.dumps(plan.to_json()), repr(summary), *(repr(w) for w in plan.warnings)):
        for piece in PIECES:
            assert piece not in text, "a text holds the key"
    assert Plan.from_json(plan.to_json()) == plan


def test_a_preview_whose_listings_were_read_has_no_failed_lookups(owned):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        h.set_products(ACS5_2023).set_geos("140").set_variables(POP)
        plan = h.plan(within=EVERYWHERE)
    assert plan.warnings == () and plan.summary().lookups_failed == 0 and plan.summary().data_requests > 0
