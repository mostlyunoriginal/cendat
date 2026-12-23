"""The key appears in no text the helper makes: its repr, any error, the
reporter's lines, the ``cendat`` logger."""

import io
import logging

import pytest

from cendat.contracts import CendatError, CredentialError, QueryError
from cendat.helper import CenDatHelper
from cendat.report import ConsoleReporter
from cendat.testing import TEST_KEY
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2023, KEY_LIKE_VARIABLE

POP = "B01001_001E"
#: The parts of a key an error could repeat if it quoted a value: its start.
PIECES = (TEST_KEY, TEST_KEY[:12], KEY_LIKE_VARIABLE, KEY_LIKE_VARIABLE[:12])


def texts_of(error):
    out = [str(error), repr(error)]
    for issue in getattr(error, "issues", ()):
        out += [issue.message, str(issue.value), repr(issue.path), repr(issue)]
    return out


def assert_no_key(*texts):
    for text in texts:
        for piece in PIECES:
            assert piece not in text, "a text holds the key"


def test_the_repr_never_holds_the_key(owned):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        assert_no_key(repr(h), repr(h.selection))
        assert "key loaded" in repr(h)


@pytest.mark.parametrize("call", [
    lambda h: h.set_variables(TEST_KEY),
    lambda h: h.set_variables([POP, TEST_KEY]),
    lambda h: h.set_groups(TEST_KEY),
    lambda h: h.set_geos(TEST_KEY),
    lambda h: h.set_products(TEST_KEY),
    lambda h: h.set_products(f"{TEST_KEY}@2023"),
    lambda h: h.codes(TEST_KEY),
    lambda h: h.codes("040", product=TEST_KEY),
    lambda h: h.describe_groups(TEST_KEY),
    lambda h: h.list_variables(patterns=TEST_KEY),
])
def test_the_key_given_as_a_name_is_refused_without_being_repeated(owned, call):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        h.set_products(ACS5_2023)
        with pytest.raises(QueryError) as caught:
            call(h)
        assert caught.value.codes == ("query.contains_key",)
        assert_no_key(*texts_of(caught.value))
        try:
            h.get_data()
        except CendatError as later:  # an edit that failed is named, never quoted
            assert_no_key(*texts_of(later))


def test_a_key_selected_as_a_variable_before_it_was_loaded_is_refused_at_the_start(owned, caplog):
    out = io.StringIO()
    with caplog.at_level(logging.DEBUG, logger="cendat"):
        with CenDatHelper(reporter=ConsoleReporter(out)) as h:
            h.set_products(ACS5_2023).set_geos("040").set_variables([POP, KEY_LIKE_VARIABLE])
            h.load_key(KEY_LIKE_VARIABLE)
            with pytest.raises(QueryError) as caught:
                h.get_data()
            assert caught.value.codes == ("query.contains_key",)
            assert_no_key(*texts_of(caught.value), repr(h))
    assert out.getvalue() == ""  # nothing was reported for a run that never started
    assert_no_key(caplog.text)


def test_a_whole_session_writes_and_logs_no_key(owned, caplog):
    out = io.StringIO()
    with caplog.at_level(logging.DEBUG, logger="cendat"):
        with CenDatHelper(2023, TEST_KEY, reporter=ConsoleReporter(out)) as h:
            h.set_products("acs/acs5").set_geos("050").set_variables(POP)
            h.get_data(within={"state": "10"}, verbose=True).close()
            owned.transport.inject(Fault("data", "fail_final"))
            with pytest.raises(CendatError) as caught:
                h.get_data(within={"state": "10"}, verbose=True)
            result = caught.value.result
            assert_no_key(*texts_of(caught.value), repr(result), *(repr(dict(f)) for f in result.failures))
            result.close()
            plan = h.plan(within={"state": "10"})
            assert_no_key(repr(plan.summary()))
    assert out.getvalue().count("Finished:") == 2
    assert_no_key(out.getvalue(), caplog.text)


def test_a_malformed_key_is_not_repeated(owned):
    bad = TEST_KEY[:20] + "!"
    with pytest.raises(CredentialError) as caught:
        CenDatHelper(key=bad, reporter=None)
    for text in texts_of(caught.value):
        assert TEST_KEY[:12] not in text
