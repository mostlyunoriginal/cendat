"""The helper's less travelled paths: values of the wrong kind, records
that name nothing, an engine that fails to close, an interrupted fetch,
and the reporter's lines for rarer events."""

import io
import logging
import pickle
import threading

import pytest

import cendat.helper as helper_module
from cendat.contracts import (
    Clause,
    EventsDropped,
    LevelRecord,
    LevelRef,
    MetadataUnavailableError,
    ProductRef,
    Query,
    QueryError,
    RetryScheduled,
    RunState,
    SelectionError,
    Target,
    ThrottleChanged,
    VariableRecord,
    Variables,
)
from cendat.helper import CenDatHelper
from cendat.report import DEFAULT, ConsoleReporter, event_line
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import not_found
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2022, ACS5_2023

from .conftest import WAIT

POP = "B01001_001E"
RUN = "r-0123456789abcdef"


def test_values_of_the_wrong_kind_are_query_errors(helper):
    helper.set_products(ACS5_2023).set_geos("040").set_variables(POP)
    for call in (lambda: helper.set_variables(b"B01001_001E"), lambda: helper.set_variables(42),
                 lambda: helper.set_variables([POP, 42]), lambda: helper.set_geos([42]),
                 lambda: helper.set_products([ACS5_2023, 42]), lambda: helper.describe_groups([1]),
                 lambda: helper.codes("040", product="Not a title of any product"),
                 lambda: helper.get_data(verbose="yes"), lambda: helper.plan(timeout="soon")):
        with pytest.raises(QueryError):
            call()
        helper.dismiss_failed_edit()
    with pytest.raises(TypeError):
        CenDatHelper(engine=object())


def test_products_that_do_not_exist_in_any_form(helper):
    for given in (ProductRef(dataset="no/such", vintage=2023), "nonsense title", "acs/acs5@1999"):
        with pytest.raises(SelectionError) as caught:
            helper.set_products(given)
        assert caught.value.codes == ("selection.unknown_product",)
    helper.set_years(1999)
    with pytest.raises(SelectionError) as caught:
        helper.set_products("acs/acs5")
    assert "none of the years" in str(caught.value)


def test_records_that_name_nothing_in_their_product(helper):
    helper.set_products(ACS5_2023)
    planet = LevelRecord(product=ACS5_2023, level=LevelRef(name="planet", sumlev="999"))
    with pytest.raises(SelectionError) as caught:
        helper.set_geos(planet)
    assert caught.value.codes == ("selection.unknown_level",)
    with pytest.raises(SelectionError) as caught:
        helper.set_geos(LevelRecord(product=ACS5_2022, level=LevelRef(name="state", sumlev="040")))
    assert caught.value.codes == ("selection.product_not_selected",)
    with pytest.raises(SelectionError) as caught:
        helper.set_variables(VariableRecord(product=ACS5_2023, name="NOPE_001E", label="Nope"))
    assert caught.value.codes == ("selection.unknown_variable",)


def test_a_view_of_something_the_catalog_does_not_list_says_so(owned):
    query = Query(targets=(Target(product=ProductRef(dataset="no/such", vintage=2023), level=LevelRef(name="state", sumlev="040"),
                                  measures=Variables(names=(POP,))),), scope=(Clause(),))
    with CenDatHelper.from_query(query, reporter=None) as h:
        with pytest.raises(SelectionError) as caught:
            h.products
        assert caught.value.codes == ("selection.unknown_product",)
    query = Query(targets=(Target(product=ACS5_2023, level=LevelRef(name="state", sumlev="040"),
                                  measures=Variables(names=("NOPE_001E",))),), scope=(Clause(),))
    with CenDatHelper.from_query(query, reporter=None) as h:
        assert [r.name for r in h.geos] == ["040"]
        with pytest.raises(SelectionError) as caught:
            h.variables
        assert caught.value.codes == ("selection.unknown_variable",)


def test_describe_groups_over_metadata_that_cannot_be_read(owned):
    owned.api.serve("/data/2022/acs/acs5/groups.json", not_found())
    with CenDatHelper(years=[2022, 2023], key=TEST_KEY, reporter=None) as h:
        h.set_products("acs/acs5")
        with pytest.raises(MetadataUnavailableError):
            h.describe_groups("B01001")


def test_an_engine_that_fails_to_close_is_logged_not_raised(owned, caplog):
    h = CenDatHelper(reporter=None)
    engine = h.engine

    def broken(timeout=5.0):
        raise RuntimeError("cannot close")

    engine.close, real = broken, engine.close
    with caplog.at_level(logging.WARNING, logger="cendat"):
        assert h.close() == ("engine.close",)
    assert any("closing the helper's engine failed" in r.getMessage() for r in caplog.records)
    del engine.close
    real(5)


def test_which_threads_count_as_the_engines():
    class NoRegister:
        pass

    class Failing:
        def lives(self):
            raise RuntimeError("no register")

    class WithFailing:
        supervisor = Failing()

    answers = []

    def look():
        answers.append((helper_module._on_engine_thread(NoRegister()), helper_module._on_engine_thread(WithFailing())))

    assert helper_module._on_engine_thread(NoRegister()) is False
    t = threading.Thread(target=look, name="cendat-run-test")
    t.start()
    t.join(WAIT)
    assert answers == [(True, True)]


def test_ctrl_c_during_get_data_cancels_the_run_waits_for_it_and_reraises(helper, owned):
    helper.set_products(ACS5_2023).set_geos("040").set_variables(POP)
    held = owned.transport.inject(Fault("data", "stall"))
    engine = helper.engine
    started = []

    class Interrupted:
        def __init__(self, run):
            self.run = run

        def __getattr__(self, name):
            return getattr(self.run, name)

        def result(self, timeout=None):
            assert held.wait_entered(WAIT)
            raise KeyboardInterrupt

    def start(query, **kwargs):
        run = real_start(query, **kwargs)
        started.append(run)
        return Interrupted(run)

    real_start, engine.start = engine.start, start
    try:
        with pytest.raises(KeyboardInterrupt):
            helper.get_data()
    finally:
        del engine.start
        held.lift()
    (run,) = started
    assert run.state == RunState.CANCELLED


def test_the_reporters_lines_for_rarer_events():
    retry = RetryScheduled(run_id=RUN, seq=2, at=0.0, work_id="w000001", attempt=1, delay=2.0, reason="server_error")
    throttle = ThrottleChanged(run_id=RUN, seq=3, at=0.0, host="api.census.gov", limit=4, reason="slow replies")
    dropped = EventsDropped(run_id=RUN, seq=4, at=0.0, count=12)
    assert [event_line(e) for e in (retry, throttle, dropped)] == [None, None, None]
    assert [event_line(e, verbose=True) for e in (retry, throttle, dropped)] == [
        "    w000001 will be tried again (server_error)",
        "    At most 4 requests at once to api.census.gov (slow replies)",
        "    (12 request lines not shown: the run outpaced the console)",
    ]
    assert repr(ConsoleReporter()) == "ConsoleReporter(sys.stdout)"
    assert repr(ConsoleReporter(io.StringIO())) == "ConsoleReporter(StringIO)"
    assert pickle.loads(pickle.dumps(DEFAULT)) is DEFAULT
