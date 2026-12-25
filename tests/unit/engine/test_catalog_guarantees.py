"""The metadata catalog's guarantees at their edges: a fetch others can see
is always settled, whatever interrupts its start; a key never becomes part
of a request, a name or a message; parent paths and sends are bounded
before they happen; a search reads the product list once; a cancel decides
against completion once; a filter the call cannot apply is refused; only
the service's own evidence of "none" is remembered; a listing is read a
batch at a time; and each send takes a place under the supervisor's limit.

Order is fixed with gates the test kit notifies, the supervisor's own
account and bounded waits; nothing rests on a sleep."""

import inspect
import sys
import threading
import tracemalloc

import pytest

from cendat.contracts import (
    LevelRef,
    MetadataUnavailableError,
    OperationCancelled,
    PlanPolicy,
    ProductRef,
    QueryError,
    SelectionError,
)
from cendat.engine import CancelToken, Credential
from cendat.engine import catalog as module
from cendat.engine.catalog import MetadataCatalog
from cendat.engine.clock import VirtualClock
from cendat.engine.replies import decode_reply
from cendat.engine.supervisor import Supervisor
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import MetadataService, document, not_found, status
from cendat.testing.fake_api import HttpResponse
from cendat.testing.transport import FakeTransport
from cendat.testing.world import ACS5_2022, ACS5_2023, COUNTY, LISTED, STATE, TRACT

from .catalog_support import DHC_2020, PUMS_2022, WAIT, Caller, catalog, path_of, serve_recorded, until, waiters

VARIABLES = path_of(ACS5_2023, "variables.json")
GROUPS = path_of(ACS5_2023, "groups.json")
HTTP = pytest.mark.parametrize("http", [False, True], ids=["fake", "http"])


class Interrupt(BaseException):
    """Stands for an interruption (``KeyboardInterrupt`` and the like)."""


def _idle(cat) -> bool:
    return cat.supervisor.wait_until(lambda state, acts: not acts, WAIT)


def _ready(cat) -> None:
    cat.products()
    assert _idle(cat)


@pytest.fixture
def budget(monkeypatch):
    """Set the ceiling of sends of one codes() call."""
    return lambda n: monkeypatch.setattr(module, "MAX_CODE_REQUESTS", n)


# --------------------------------------------------------------------------
# A fetch others can see is always settled
# --------------------------------------------------------------------------


def _lines(function, first=None, last=None) -> set:
    """The line numbers of ``function``'s source from the line holding
    ``first`` to the line holding ``last`` (inclusive; the whole function
    when None)."""
    source, start = inspect.getsourcelines(function)
    lo, hi = 0, len(source) - 1
    if first is not None:
        lo = next(i for i, line in enumerate(source) if first in line)
    if last is not None:
        hi = next(i for i in range(lo, len(source)) if last in source[i])
    return {start + i for i in range(lo, hi + 1)}


class _Injector:
    """Raise :class:`Interrupt` before the ``at``-th line reached inside the
    watched lines of the watched functions, once. A line is counted when it
    is first reached in its frame: Python also reports a ``with`` line as
    its block ends, where an exception raised by a tracer would skip the
    lock's release, which is not a point a program can be interrupted at
    by a signal handler in the code under test."""

    def __init__(self, watched: dict, at: int) -> None:
        self.watched = {f.__code__: lines for f, lines in watched.items()}
        self.at = at
        self.seen = 0
        self.fired = False
        self.reached: set = set()

    def local(self, frame, event, arg):
        if event == "line" and frame.f_lineno in self.watched.get(frame.f_code, ()):
            mark = (id(frame), frame.f_lineno)
            if mark in self.reached:
                return self.local
            self.reached.add(mark)
            if not self.fired and self.seen == self.at:
                self.fired = True
                raise Interrupt()
            self.seen += 1
        return self.local

    def __call__(self, frame, event, arg):
        if frame.f_code in self.watched:
            return self.local
        return None


def _check_settled(cat, service) -> None:
    """No fetch pending, nothing registered, a second caller is answered,
    and close() reports nothing."""
    assert until(lambda: cat.pending() == ())
    assert _idle(cat)
    assert len(cat.variables(ACS5_2023)) == 78
    assert _idle(cat)
    assert cat.close(timeout=WAIT) == ()


def test_an_interruption_at_any_line_of_a_fetchs_start_settles_it():
    """Each line from the fetch's publication to its hand-over is
    interrupted in turn. The line event Python reports again when a
    ``with lock:`` block ends is left out: a tracer raising there skips the
    lock's release, a hazard of this way of injecting, not of the catalog."""
    caller_lines = {
        MetadataCatalog._shared: _lines(MetadataCatalog._shared, "with self._lock:", "return self._wait(fetch, cancel)"),
        MetadataCatalog._start: _lines(MetadataCatalog._start, "try:"),
    }
    fired = 0
    for at in range(200):
        cat, service, _ = catalog()
        _ready(cat)
        injector = _Injector(caller_lines, at)
        previous = sys.gettrace()
        sys.settrace(injector)
        try:
            cat.variables(ACS5_2023)
        except Interrupt:
            pass
        finally:
            sys.settrace(previous)
        if not injector.fired:
            break
        fired += 1
        _check_settled(cat, service)
    assert fired >= 8  # every line from publication to the hand-over was tried
    assert not injector.fired


def test_an_interruption_of_the_fetchs_thread_before_its_protected_body_settles_it():
    worker_lines = {MetadataCatalog._carry: _lines(MetadataCatalog._carry, "if not fetch.handoff.take():",
                                                   "self._carry_taken(fetch, work)"),
                    MetadataCatalog._carry_taken: _lines(MetadataCatalog._carry_taken, "value: Any = None",
                                                         "value = work(fetch)")}
    fired = 0
    for at in range(50):
        cat, service, _ = catalog()
        _ready(cat)
        injector = _Injector(worker_lines, at)
        previous = threading.gettrace()
        threading.settrace(injector)
        try:
            try:
                outcome = cat.variables(ACS5_2023)
            except MetadataUnavailableError as exc:
                outcome = exc
        finally:
            threading.settrace(previous)
        if not injector.fired:
            assert len(outcome) == 78
            break
        assert isinstance(outcome, MetadataUnavailableError)  # the waiter is answered, never left waiting
        fired += 1
        _check_settled(cat, service)
    assert fired >= 3


# --------------------------------------------------------------------------
# A key never becomes part of a request, a name or a message
# --------------------------------------------------------------------------


def _keyed_calls(cat):
    yield "group", lambda: cat.group_schema(ACS5_2023, TEST_KEY)
    yield "group, upper case", lambda: cat.group_schema(ACS5_2023, TEST_KEY.upper())
    yield "product", lambda: cat.levels(ProductRef(dataset=TEST_KEY, vintage=2023))
    yield "level name", lambda: cat.codes(ACS5_2023, LevelRef(name=f"x{TEST_KEY}", requires=()))
    yield "level parent", lambda: cat.codes(ACS5_2023, LevelRef(name="county", requires=(TEST_KEY,)))
    yield "within code", lambda: cat.codes(ACS5_2023, COUNTY, within={"state": [TEST_KEY, "10"]})
    yield "within name", lambda: cat.codes(ACS5_2023, COUNTY, within={TEST_KEY: "10"})
    yield "pattern", lambda: cat.codes(ACS5_2023, COUNTY, within={"state": "10"}, pattern=TEST_KEY)
    yield "search pattern", lambda: cat.search("variables", products=ACS5_2023, patterns=["income", TEST_KEY])
    yield "search groups", lambda: cat.search("variables", products=ACS5_2023, groups=[TEST_KEY])
    yield "search products", lambda: cat.search("groups", products=[ProductRef(dataset=TEST_KEY, vintage=2023)])


@HTTP
def test_a_key_given_as_a_name_code_or_pattern_is_refused_before_anything_is_built(http):
    cat, service, _ = catalog(http=http)
    _ready(cat)
    before = service.count()
    for what, call in _keyed_calls(cat):
        with pytest.raises(QueryError) as caught:
            call()
        issue = caught.value.issues[0]
        assert issue.code == "query.contains_key", what
        assert TEST_KEY not in str(caught.value) and TEST_KEY.upper() not in str(caught.value), what
    # Nothing was sent, published or registered under such a name.
    assert service.count() == before and cat.pending() == () and _idle(cat)
    assert not any(TEST_KEY in url.split("&key=")[0] for _, url in service.requests())


def test_a_key_in_within_and_in_a_name_is_refused_with_the_engines_error():
    held = Credential("f" * 40)
    cat, service, _ = catalog(held=(held,))
    _ready(cat)
    before = service.count()
    for call in (lambda: cat.codes(ACS5_2023, COUNTY, within={"state": "f" * 40}),
                 lambda: cat.group_schema(ACS5_2023, "B" + "f" * 40),
                 lambda: cat.group_schema(ACS5_2023, TEST_KEY)):
        with pytest.raises(QueryError) as caught:
            call()
        assert caught.value.issues[0].code == "query.contains_key"
    assert service.count() == before


def test_a_metadata_reply_that_repeats_the_catalogs_own_key_is_refused_and_not_remembered():
    service = MetadataService()
    service.serve(VARIABLES, document({"variables": {"B01001_001E": {"label": f"Total {TEST_KEY}"}}}))
    cat, _, _ = catalog(service)  # held left empty: the catalog's own key is always looked for
    for _ in range(2):
        with pytest.raises(MetadataUnavailableError) as caught:
            cat.variables(ACS5_2023)
        assert "credential_echo" in str(caught.value) and TEST_KEY not in str(caught.value)
    assert service.count(VARIABLES) == 2  # not remembered


def test_a_404_that_repeats_a_key_is_that_failure_not_a_remembered_unknown_group():
    service = MetadataService()
    page = HttpResponse(404, (("Content-Type", "text/html;charset=utf-8"),),
                        f"<html><title>HTTP Status 404 - Not Found</title>{TEST_KEY}</html>".encode())
    service.serve(path_of(ACS5_2023, "groups/B99999.json"), page)
    cat, _, _ = catalog(service)
    for _ in range(2):
        with pytest.raises(MetadataUnavailableError) as caught:
            cat.group_schema(ACS5_2023, "B99999")
        assert "credential_echo" in str(caught.value)
    assert service.count(path_of(ACS5_2023, "groups/B99999.json")) == 2
    service.serve(path_of(ACS5_2023, "groups/B99999.json"), not_found())
    for _ in range(2):
        with pytest.raises(SelectionError):
            cat.group_schema(ACS5_2023, "B99999")
    assert service.count(path_of(ACS5_2023, "groups/B99999.json")) == 3  # a plain 404 is remembered


# --------------------------------------------------------------------------
# Paths and sends are bounded before they happen
# --------------------------------------------------------------------------


def test_parent_paths_are_counted_before_they_are_built(monkeypatch):
    built = []
    real = module._grow

    def counting(paths, parent, values_of, budget):
        out = real(paths, parent, values_of, budget)
        built.append(len(out))
        return out

    monkeypatch.setattr(module, "_grow", counting)
    cat, service, _ = catalog(serve_recorded(MetadataService()))
    level = next(r.level for r in cat.levels(DHC_2020) if r.level.sumlev == "154")
    assert level.requires == ("state", "county", "tract", "block group")
    within = {"state": [f"{i:02d}" for i in range(1, 21)], "county": [f"{i:03d}" for i in range(1, 101)],
              "tract": [f"{i:06d}" for i in range(1, 101)]}
    with pytest.raises(QueryError) as caught:
        cat.codes(DHC_2020, level, within=within)
    assert caught.value.issues[0].code == "query.too_large"
    # 20 then 2,000 paths were built; the 200,000 were refused before any was.
    assert built == [20, 2000]
    assert service.count(path_of(DHC_2020)) == 0


def test_paths_grown_one_at_a_time_stop_at_the_bound(monkeypatch):
    monkeypatch.setattr(module, "_MAX_PATHS", 5)
    budget = module._Budget()
    budget.limit = 1
    calls = []

    def values(path):
        for i in range(100):
            calls.append(i)
            if i > 10:
                raise AssertionError("read past the bound")
            yield (f"{i:03d}",)

    with pytest.raises(QueryError):
        module._grow([()], "county", values, budget)
    assert len(calls) == 6


def test_the_ceiling_of_a_listing_counts_every_send_retries_included(budget):
    budget(1)
    service = MetadataService()
    service.script(path_of(ACS5_2023), status(503))
    cat, _, _ = catalog(service, retries=3)
    with pytest.raises(QueryError) as caught:
        cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    issue = caught.value.issues[0]
    assert issue.code == "query.too_large" and "more than 1 requests" in issue.message
    assert service.count(path_of(ACS5_2023)) == 1  # one send, not two
    budget(2)
    service.script(path_of(ACS5_2023), status(503))
    assert len(cat.codes(ACS5_2023, COUNTY, within={"state": "10"})) == 3
    assert service.count(path_of(ACS5_2023)) == 3


def test_the_ceiling_is_shared_by_the_parents_listed_first_retries_included(budget):
    # LISTED's tracts need their county named: in state 72, 1 listing of
    # counties, then 2 of tracts; one 503 on the way makes it four sends.
    budget(3)
    service = MetadataService()
    service.script(path_of(LISTED), status(503))
    cat, _, _ = catalog(service)
    with pytest.raises(QueryError):
        cat.codes(LISTED, TRACT, within={"state": "72"})
    # The counties took two sends; the two listings of tracts that would
    # pass the ceiling were refused before either was sent.
    assert service.count(path_of(LISTED)) == 2
    budget(4)
    service = MetadataService()
    service.script(path_of(LISTED), status(503))
    cat, _, _ = catalog(service)
    assert len(cat.codes(LISTED, TRACT, within={"state": "72"})) == 3 and service.count(path_of(LISTED)) == 4


def test_a_caller_joined_to_a_fetch_is_refused_only_by_its_own_ceiling(monkeypatch):
    service = MetadataService()
    cat, _, _ = catalog(service)
    _ready(cat)
    cat.codes(ACS5_2023, STATE)  # the levels and the column are read first
    assert _idle(cat)
    before = service.count(path_of(ACS5_2023))
    service.script(path_of(ACS5_2023), status(503))  # the shared fetch has a retry to make
    gate = service.hold(path_of(ACS5_2023))
    monkeypatch.setattr(module, "MAX_CODE_REQUESTS", 1)  # the starter can make one send
    starter = Caller(cat.codes, ACS5_2023, COUNTY, within={"state": "10"})
    starter.start()
    try:
        assert gate.wait_entered(WAIT) and until(lambda: waiters(cat, "codes") == 1)
        monkeypatch.setattr(module, "MAX_CODE_REQUESTS", 5)  # the joined caller has five
        joined = Caller(cat.codes, ACS5_2023, COUNTY, within={"state": "10"})
        joined.start()
        assert until(lambda: waiters(cat, "codes") == 2)
    finally:
        gate.release()
    value, error = starter.outcome()
    assert isinstance(error, QueryError) and error.issues[0].code == "query.too_large"
    assert "more than 1 requests" in error.issues[0].message
    value, error = joined.outcome()
    assert error is None and [r.code for r in value] == ["001", "003", "005"]
    # The starter's 503 and the joined caller's own listing: two sends.
    assert service.count(path_of(ACS5_2023)) - before == 2


# --------------------------------------------------------------------------
# A search reads the product list once
# --------------------------------------------------------------------------


def test_a_search_whose_product_list_cannot_be_read_fails_once():
    service = MetadataService()
    service.serve("/data.json", status(503))
    cat, _, _ = catalog(service, retries=3)
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.search("variables", products=[ACS5_2022, ACS5_2023, LISTED, ProductRef(dataset="acs/acs1", vintage=2023)])
    assert len(caught.value.issues) == 1 and caught.value.retryable
    assert service.count("/data.json") == 4  # one fetch's worth: 1 + 3 retries


def test_a_partial_search_keeps_each_record_with_its_own_product():
    cat, service, _ = catalog()
    whole = {p: cat.search("variables", products=p, patterns="B0100").records for p in (ACS5_2023, LISTED)}
    cat.refresh()
    service.serve(path_of(ACS5_2022, "variables.json"), status(503))
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.search("variables", products=[ACS5_2022, ACS5_2023, LISTED], patterns="B0100")
    partial = caught.value.partial
    assert partial.products == (ACS5_2023, LISTED)
    assert [i.product for i in caught.value.issues] == [ACS5_2022]
    assert [r for r in partial if r.product == ACS5_2023] == list(whole[ACS5_2023])
    assert [r for r in partial if r.product == LISTED] == list(whole[LISTED])
    assert {r.product for r in partial} == {ACS5_2023, LISTED}


def test_a_search_keeps_its_generation_for_every_product_across_a_refresh():
    cat, service, _ = catalog()
    _ready(cat)
    old = cat.variables(LISTED)  # generation 1 remembers LISTED's list
    service.serve(path_of(LISTED, "variables.json"),
                  document({"variables": {"Z_NEW": {"label": "only in the new generation"}}}))
    gate = service.hold(VARIABLES)
    search = Caller(cat.search, "variables", products=[ACS5_2023, LISTED])
    search.start()
    try:
        assert gate.wait_entered(WAIT)
        assert cat.refresh() == 2  # while the search is on its first product
    finally:
        gate.release()
    listing, error = search.outcome()
    assert error is None and listing.generation == 1
    assert [r for r in listing if r.product == LISTED] == list(old)
    assert service.count(path_of(LISTED, "variables.json")) == 1
    assert [v.name for v in cat.variables(LISTED)] == ["Z_NEW"]


# --------------------------------------------------------------------------
# What is remembered of codes
# --------------------------------------------------------------------------


def test_a_failed_listing_is_not_remembered_and_the_next_call_lists_again():
    service = MetadataService()
    service.script(path_of(ACS5_2023), status(503))
    cat, _, _ = catalog(service, retries=0)
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert caught.value.retryable
    assert len(cat.codes(ACS5_2023, COUNTY, within={"state": "10"})) == 3
    assert service.count(path_of(ACS5_2023)) == 2


def test_two_products_with_the_same_level_and_path_keep_their_own_listings():
    service = MetadataService()
    params = {"get": "NAME", "for": "county:*", "in": "state:10"}
    service.serve(path_of(ACS5_2022), document([["NAME", "state", "county"], ["Old Kent", "10", "001"]]), params=params)
    cat, _, _ = catalog(service)
    new = cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    old = cat.codes(ACS5_2022, COUNTY, within={"state": "10"})
    assert [(r.product, r.code, r.name) for r in old] == [(ACS5_2022, "001", "Old Kent")]
    assert {r.product for r in new} == {ACS5_2023} and len(new) == 3
    assert old.products == (ACS5_2022,) and new.products == (ACS5_2023,)
    assert service.count(path_of(ACS5_2022)) == 1 and service.count(path_of(ACS5_2023)) == 1


def test_a_pinned_snapshot_keeps_its_listing_after_a_refresh():
    service = MetadataService()
    cat, _, _ = catalog(service)
    pinned = cat.snapshot()
    first = pinned.codes(ACS5_2023, COUNTY, within={"state": "10"})
    cat.refresh()
    service.serve(path_of(ACS5_2023), document([["NAME", "state", "county"], ["Renamed", "10", "001"]]),
                  params={"get": "NAME", "for": "county:*", "in": "state:10"})
    again = pinned.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert again == first and again.generation == 1 and service.count(path_of(ACS5_2023)) == 1
    fresh = cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert [r.name for r in fresh] == ["Renamed"] and fresh.generation == 2


def test_two_levels_that_make_the_same_request_share_one_fetch():
    service = MetadataService()
    geography = {"fips": [{"name": "state", "geoLevelDisplay": "040"},
                          {"name": "state", "geoLevelDisplay": "041"}]}
    service.serve(path_of(ACS5_2023, "geography.json"), document(geography))
    cat, _, _ = catalog(service)
    one, other = (r.level for r in cat.levels(ACS5_2023))
    gate = service.hold(path_of(ACS5_2023))
    callers = [Caller(cat.codes, ACS5_2023, one), Caller(cat.codes, ACS5_2023, other)]
    for c in callers:
        c.start()
    try:
        assert gate.wait_entered(WAIT)
        assert until(lambda: waiters(cat, "codes") == 2)
        assert [name for name, _ in cat.pending()] == ["cendat-fetch-codes-acs/acs5@2023-state-g1"]
    finally:
        gate.release()
    (a, ea), (b, eb) = (c.outcome() for c in callers)
    assert ea is None and eb is None
    assert {r.level for r in a} == {one} and {r.level for r in b} == {other} and a.names == b.names
    assert service.count(path_of(ACS5_2023)) == 1


# --------------------------------------------------------------------------
# A cancel decides against completion once
# --------------------------------------------------------------------------


def test_a_caller_that_cancels_before_its_wait_ends_is_cancelled_even_when_the_answer_has_arrived():
    for _ in range(16):
        cat, service, _ = catalog()
        _ready(cat)
        gate = service.hold(VARIABLES)
        token = CancelToken()
        caller = Caller(cat.variables, ACS5_2023, cancel=token)
        caller.start()
        try:
            assert gate.wait_entered(WAIT) and until(lambda: waiters(cat, "variables") == 1)
            token.cancel()
        finally:
            gate.release()
        value, error = caller.outcome()
        assert isinstance(error, OperationCancelled) and value is None
        # The fetch went on, and its answer is remembered for the next caller.
        assert _idle(cat)
        assert len(cat.variables(ACS5_2023)) == 78 and service.count(VARIABLES) == 1


def test_a_cancel_after_the_answer_was_returned_changes_nothing():
    for _ in range(16):
        cat, service, _ = catalog()
        _ready(cat)
        gate = service.hold(VARIABLES)
        token = CancelToken()
        caller = Caller(cat.variables, ACS5_2023, cancel=token)
        caller.start()
        assert gate.wait_entered(WAIT)
        gate.release()
        value, error = caller.outcome()
        token.cancel()
        assert error is None and len(value) == 78


def test_a_token_that_cannot_notify_is_still_looked_at():
    class Flag:
        cancelled = False

    cat, service, _ = catalog()
    _ready(cat)
    gate = service.hold(VARIABLES)
    flag = Flag()
    caller = Caller(cat.variables, ACS5_2023, cancel=flag)
    caller.start()
    try:
        assert gate.wait_entered(WAIT) and until(lambda: waiters(cat, "variables") == 1)
        flag.cancelled = True
        value, error = caller.outcome()
        assert isinstance(error, OperationCancelled)
    finally:
        gate.release()
    assert _idle(cat)


# --------------------------------------------------------------------------
# A filter the call cannot apply is refused
# --------------------------------------------------------------------------


def test_filters_a_call_cannot_apply_are_refused_before_anything_is_read():
    cat, service, _ = catalog()
    with pytest.raises(QueryError) as caught:
        cat.search("products", products=[ACS5_2023])
    assert caught.value.issues[0].code == "query.bad_value" and caught.value.issues[0].field == "products"
    with pytest.raises(QueryError):
        cat.search("products", products=[])
    for pattern in (["10", "44"], ("001",), b"001", 1):
        with pytest.raises(QueryError) as caught:
            cat.codes(ACS5_2023, COUNTY, within={"state": "10"}, pattern=pattern)
        assert caught.value.issues[0].code == "query.bad_pattern"
    for call in (lambda: cat.search("levels", products=ACS5_2023, groups="B01001"),
                 lambda: cat.search("variables", products=ACS5_2023, years=2023)):
        with pytest.raises(QueryError):
            call()
    assert service.count() == 0


# --------------------------------------------------------------------------
# Only the service's evidence of "none" is remembered
# --------------------------------------------------------------------------


@pytest.mark.parametrize("body", [{"fips": None}, {"groups": []}, {"message": "Down for maintenance."}, {}])
def test_a_geography_document_without_levels_or_the_default_entry_is_not_remembered(body):
    service = MetadataService()
    service.script(path_of(ACS5_2023, "geography.json"), document(body), document(body))
    cat, _, _ = catalog(service)
    for _ in range(2):
        with pytest.raises(MetadataUnavailableError) as caught:
            cat.levels(ACS5_2023)
        assert not caught.value.retryable
    assert [r.level.name for r in cat.levels(ACS5_2023)][:2] == ["state", "county"]
    assert service.count(path_of(ACS5_2023, "geography.json")) == 3


def test_a_listed_groups_document_without_members_is_not_a_remembered_unknown_group():
    service = MetadataService()
    service.script(path_of(ACS5_2023, "groups/B01001.json"), document({"variables": {}}))
    cat, _, _ = catalog(service)
    with pytest.raises(MetadataUnavailableError):
        cat.group_schema(ACS5_2023, "B01001")
    assert "B01001_001E" in cat.group_schema(ACS5_2023, "B01001").names
    assert service.count(path_of(ACS5_2023, "groups/B01001.json")) == 2


def test_a_microdata_table_is_checked_as_it_arrived_before_it_is_collapsed():
    service = serve_recorded(MetadataService())
    # The repeated state column disagrees on the second row, which
    # collapsing the observations would have discarded.
    rows = [["ST", "state", "state"], ["10", "10", "10"], ["10", "10", "44"]]
    service.serve(path_of(PUMS_2022), document(rows), params={"get": "ST", "for": "state:*"})
    cat, _, _ = catalog(service, retries=0)
    state = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "state")
    for _ in range(2):
        with pytest.raises(MetadataUnavailableError) as caught:
            cat.codes(PUMS_2022, state)
        assert caught.value.retryable and "repeated column" in str(caught.value)
    assert service.count(path_of(PUMS_2022)) == 2


def test_numeric_value_labels_of_any_length_are_compared_without_conversion():
    from cendat.engine.catalog import _label_namer

    long = "7" * 5000
    name = _label_namer(((long, "Long"), ("1", "One"), ("010", "Ten")))
    assert name("0" + long) == "Long" and name("01") == "One" and name("10") == "Ten" and name("0") is None
    assert name("9" * 6000) is None
    service = serve_recorded(MetadataService())
    variables = {"ST": {"label": "State", "values": {"item": {long: "Long", "10": "Delaware"}}}, "AGEP": {"label": "Age"}}
    service.serve(path_of(PUMS_2022, "variables.json"), document({"variables": variables}))
    service.serve(path_of(PUMS_2022), document([["ST", "state"], ["10", "10"]]), params={"get": "ST", "for": "state:*"})
    cat, _, _ = catalog(service)
    state = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "state")
    for _ in range(2):
        assert [(r.code, r.name) for r in cat.codes(PUMS_2022, state)] == [("10", "Delaware")]


# --------------------------------------------------------------------------
# Columns and the length of a request
# --------------------------------------------------------------------------


def test_a_space_padded_list_is_split_by_its_encoded_url_not_refused():
    counties = [f"{i:03d}".ljust(20) for i in range(142)]  # 2,981 bytes as text, far more encoded
    service = MetadataService()
    service.serve(path_of(ACS5_2023), status(204))
    cat, _, _ = catalog(service)
    listing = cat.codes(ACS5_2023, TRACT, within={"state": "10", "county": counties})
    assert len(listing) == 0
    urls = [url for path, url in service.requests() if path == path_of(ACS5_2023)]
    assert len(urls) >= 2 and all(len(url.encode("ascii")) <= PlanPolicy().url_budget for url in urls)
    assert all(f"&key={TEST_KEY}" in url for url in urls)  # measured with the key in use


def test_a_predicate_only_variable_is_never_the_column_and_the_fallback_can_be_asked_for():
    cases = [
        ({"NAME": {"label": "Name", "predicateOnly": True}, "B01001_001E": {"label": "Total"}}, "B01001_001E"),
        ({"Key": {"label": "Not a name a request can carry"}, "ZZZ": {"label": "Last"}}, "ZZZ"),
        ({"GEO_ID": {"label": "Geography", "predicateOnly": True}, "ZZZ": {"label": "Last"}}, "ZZZ"),
    ]
    for entries, column in cases:
        service = MetadataService()
        service.serve(path_of(LISTED, "variables.json"),
                      document({"variables": {**entries, "for": {"label": "f", "predicateOnly": True}}}))
        service.serve(path_of(LISTED), document([[column, "state", "county"], ["x", "10", "001"]]),
                      params={"get": column, "for": "county:*", "in": "state:10"})
        cat, _, _ = catalog(service)
        assert [r.code for r in cat.codes(LISTED, COUNTY, within={"state": "10"})] == ["001"], column
    service = serve_recorded(MetadataService())
    service.serve(path_of(PUMS_2022, "variables.json"), document({"variables": {
        "ST": {"label": "State", "predicateOnly": True, "values": {"item": {"10": "Delaware"}}},
        "GESTFIPS": {"label": "State", "values": {"item": {"10": "DE"}}}}}))
    service.serve(path_of(PUMS_2022), document([["GESTFIPS", "state"], ["10", "10"]]),
                  params={"get": "GESTFIPS", "for": "state:*"})
    cat, _, _ = catalog(service)
    state = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "state")
    assert [(r.code, r.name) for r in cat.codes(PUMS_2022, state)] == [("10", "DE")]


# --------------------------------------------------------------------------
# A listing is read a batch at a time
# --------------------------------------------------------------------------


class _Prebuilt:
    """The fake transport, but one data request answered with a reply
    decoded before the test measures anything."""

    def __init__(self, inner, reply):
        self.inner, self.reply = inner, reply

    def send(self, request, context):
        if request.endpoint == "data":
            return self.reply
        return self.inner.send(request, context)


def test_a_microdata_listing_is_collapsed_as_it_is_read():
    service = serve_recorded(MetadataService())
    body = document([["ST", "state"]] + [["10", "10"]] * 100_000).body
    reply = decode_reply(status=200, headers=(("Content-Type", "application/json;charset=utf-8"),), body=body,
                         expects="table")
    assert reply.outcome == "table" and reply.table.body_backed and reply.table.n_rows == 100_000
    transport = _Prebuilt(FakeTransport(service), reply)
    cat = MetadataCatalog(transport, clock=VirtualClock(), credential=Credential(TEST_KEY))
    state = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "state")
    cat.variables(PUMS_2022)
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        listing = cat.codes(PUMS_2022, state)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert [r.code for r in listing] == ["10"]
    assert peak < 3 * 2**20, f"{peak / 2**20:.1f} MiB"


# --------------------------------------------------------------------------
# Each send takes a place under the supervisor's limit
# --------------------------------------------------------------------------


def test_each_send_holds_a_place_under_the_supervisors_limit():
    supervisor = Supervisor(1)
    cat, service, transport = catalog(supervisor=supervisor)
    _ready(cat)
    held = service.hold(VARIABLES)
    first = Caller(cat.variables, ACS5_2023)
    first.start()
    assert held.wait_entered(WAIT)
    second = Caller(cat.groups, ACS5_2023)
    second.start()
    try:
        # A fetch is pending a moment before it is on the register.
        assert supervisor.wait_until(lambda state, acts: sum(a.kind == "fetch" for a in acts) == 2, WAIT)
        assert len(cat.pending()) == 2
        assert sorted(a.kind for a in supervisor.snapshot()) == ["fetch", "fetch", "send"] and supervisor.count("send") == 1
        assert service.count(GROUPS) == 0  # the second waits for a place
    finally:
        held.release()
    assert first.outcome()[1] is None and second.outcome()[1] is None
    assert service.count(GROUPS) == 1 and supervisor.peak_sends() == 1
    assert _idle(cat)


def test_the_wait_for_a_place_ends_at_close():
    supervisor = Supervisor(1)
    cat, service, _ = catalog(supervisor=supervisor)
    _ready(cat)
    held = service.hold(VARIABLES)
    first = Caller(cat.variables, ACS5_2023)
    first.start()
    assert held.wait_entered(WAIT)
    second = Caller(cat.groups, ACS5_2023)
    second.start()
    try:
        assert until(lambda: len(cat.pending()) == 2)
        tokens = supervisor.begin_close()
        for token in tokens:
            token.cancel()
        value, error = second.outcome()
        assert isinstance(error, OperationCancelled) and service.count(GROUPS) == 0
    finally:
        held.release()
    first.outcome()
    assert supervisor.wait_until(lambda state, acts: state == "closed" and not acts, WAIT)


def test_a_catalog_of_its_own_allows_the_engines_default_of_sends():
    cat, _, _ = catalog()
    assert cat.supervisor.send_limit == 32


def test_the_pending_names_of_listings_never_hold_a_key():
    cat, service, _ = catalog()
    gate = service.hold(path_of(ACS5_2023))
    caller = Caller(cat.codes, ACS5_2023, COUNTY, within={"state": "10"})
    caller.start()
    try:
        assert gate.wait_entered(WAIT)
        names = [n for n, _ in cat.pending()] + list(cat.supervisor.names())
        assert names and not any(TEST_KEY in n for n in names)
    finally:
        gate.release()
    assert caller.outcome()[1] is None


# --------------------------------------------------------------------------
# The test kit
# --------------------------------------------------------------------------


def test_the_kit_hands_a_scripted_response_to_a_request_when_it_arrives():
    from cendat.testing.fake_api import HttpRequest

    service = MetadataService()
    service.script(VARIABLES, status(503), status(429))
    url = "https://api.census.gov" + VARIABLES
    held = service.hold(VARIABLES)
    first = Caller(service, HttpRequest(url))
    first.start()
    try:
        assert held.wait_entered(WAIT)
        passing = service.hold(VARIABLES)  # later requests are no longer held
        passing.release()
        assert service(HttpRequest(url)).status == 429  # the second to arrive gets the second response
    finally:
        held.release()
    response, error = first.outcome()
    assert error is None and response.status == 503


def test_products_on_a_search_of_products_is_refused_by_every_catalog():
    from cendat.testing.catalog import ScenarioCatalog

    from .test_interfaces import catalog_scenario

    cat, service, _ = catalog()
    for each in (cat, ScenarioCatalog(catalog_scenario())):
        with pytest.raises(QueryError) as caught:
            each.search("products", products=[ACS5_2023])
        issue = caught.value.issues[0]
        assert issue.code == "query.bad_value" and issue.field == "products" and issue.path == ("products",)
    assert service.count() == 0
