"""The catalog scan: a short-lived reader of the metadata for bulk consumers.

A scan reads the product list once, then one product at a time (its levels,
groups and variables) and keeps nothing it has returned. It shares the
catalog's requests, parsers and attempts, the engine's register and its
limit on sends in flight, and it never touches the catalog's generations.
One bulk read runs at a time across the engine.

Order is fixed with gates and with what the register and the scan's gate
say; every wait is bounded."""

import gc
import weakref

import pytest

from cendat.contracts import (
    EngineSettings,
    GroupRecord,
    LevelRecord,
    MetadataUnavailableError,
    OperationCancelled,
    ProductRef,
    QueryError,
    RunStateError,
    SelectionError,
    VariableRecord,
)
from cendat.engine import CancelToken, CatalogScan, Credential, ProductBatch, create_engine
from cendat.engine import catalog_scan as scan_module
from cendat.engine.catalog import MetadataCatalog
from cendat.engine.clock import VirtualClock
from cendat.engine.supervisor import Supervisor
from cendat.testing import TEST_KEY, Scenario
from cendat.testing.catalog_kit import MetadataService, document, not_found, status
from cendat.testing.engine import ReferenceEngine
from cendat.testing.transport import FakeTransport
from cendat.testing.world import ACS5_2022, ACS5_2023, LISTED, MICRO

from .catalog_support import RECORDED_PRODUCTS, WAIT, Caller, catalog, path_of, serve_recorded, until

SCAN = "cendat-fetch-scan-acs/acs5@2023"
SEND = "cendat-send-fetch-scan-acs/acs5@2023-variables-1"


def _engine(service=None, **settings):
    service = service if service is not None else MetadataService()
    clock = VirtualClock()
    transport = FakeTransport(service, clock=clock)
    engine = create_engine(Credential(TEST_KEY), transport=transport, clock=clock, settings=EngineSettings(**settings))
    return engine, service, transport


@pytest.fixture
def made():
    """Engines made by a test, each closed after it (a held send released
    first by the test itself)."""
    engines = []

    def make(service=None, **settings):
        engine, service, transport = _engine(service, **settings)
        engines.append(engine)
        return engine, service, transport

    yield make
    for engine in engines:
        assert engine.close(WAIT) == ()


def _idle(engine) -> bool:
    """Nothing of the engine registered, and every thread it started has
    returned (a fetch's thread lets go of what it built when it returns)."""
    supervisor = engine.supervisor
    return supervisor.wait_until(lambda state, acts: not acts, WAIT) and until(
        lambda: not supervisor.lives() and not supervisor.ended_threads())


def _paths(product) -> tuple:
    return tuple(path_of(product, f"{e}.json") for e in ("geography", "groups", "variables"))


def _sent_to(service, product) -> int:
    return sum(service.count(p) for p in _paths(product))


# --------------------------------------------------------------------------
# What a scan reads, and what it returns
# --------------------------------------------------------------------------


def test_a_scan_reads_the_product_list_once_and_one_product_in_one_batch(made):
    engine, service, transport = made()
    with engine.catalog_scan() as scan:
        assert isinstance(scan, CatalogScan)
        products = scan.products()
        assert scan.products() is products and {r.ref for r in products} >= {ACS5_2023, MICRO}
        batch = scan.read(ACS5_2023)
        scan.read(ACS5_2022)
        assert service.count("/data.json") == 1
    assert isinstance(batch, ProductBatch) and batch.product.ref == ACS5_2023
    assert [r.level.name for r in batch.levels] == ["state", "county", "tract"]
    assert [g.name for g in batch.groups] == ["B01001"]
    assert len(batch.variables) == 78 and all(v.product == ACS5_2023 for v in batch.variables)
    with pytest.raises(AttributeError):
        batch.levels = ()  # immutable
    # Metadata requests carry no key.
    assert all(not s.keyed for s in transport.sends())


def test_a_scan_does_not_touch_the_catalogs_generation_and_a_snapshot_keeps_reading_its_own(made):
    engine, service, _ = made()
    cat = engine.catalog
    variables = path_of(ACS5_2023, "variables.json")
    pinned = cat.snapshot()
    a = pinned.variables(ACS5_2023)  # generation A, read through the snapshot
    held_before = dict(cat._current.values)
    requests_before = service.count()
    # The service now answers generation B.
    b_doc = {"variables": {"B99001_001E": {"label": "Estimate!!Total", "concept": "B", "predicateType": "int",
                                           "group": "B99001"},
                           "for": {"label": "Census API FIPS 'for' clause", "predicateOnly": True}}}
    service.serve(variables, document(b_doc))
    with engine.catalog_scan() as scan:
        batch = scan.read(ACS5_2023)
    assert [v.name for v in batch.variables] == ["B99001_001E", "for"]
    # The scan read the product list and the three documents itself.
    assert service.count() - requests_before == 4
    # The snapshot still reads A, and the catalog was neither warmed nor rotated.
    assert pinned.variables(ACS5_2023) is a and cat.variables(ACS5_2023) is a
    assert cat.generation == 1 and cat._current.values.keys() == held_before.keys()
    assert all(cat._current.values[k] is v for k, v in held_before.items())
    assert cat.pending() == () and service.count() - requests_before == 4
    before = service.count(path_of(ACS5_2023, "geography.json"))
    cat.levels(ACS5_2023)  # never read by the catalog: the scan did not warm it
    assert service.count(path_of(ACS5_2023, "geography.json")) == before + 1


def test_a_product_without_groups_or_without_levels_is_an_empty_answer(made):
    service = MetadataService()
    service.serve(path_of(MICRO, "geography.json"), document({"default": [{"isDefault": "true"}]}))
    engine, service, _ = made(service)
    with engine.catalog_scan() as scan:
        listed = scan.read(LISTED)
        micro = scan.read(MICRO)
    assert listed.groups == () and listed.levels and listed.variables
    assert micro.levels == () and micro.variables


def test_an_unknown_product_and_a_product_that_is_not_a_reference_are_refused(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    with pytest.raises(SelectionError) as caught:
        scan.read(ProductRef(dataset="acs/acs1", vintage=2023))
    assert caught.value.issues[0].code == "selection.unknown_product"
    with pytest.raises(QueryError):
        scan.read("acs/acs5@2023")
    assert service.count() == 1  # the product list only
    scan.close()


def test_the_directory_is_capped(made, monkeypatch):
    monkeypatch.setattr(scan_module, "MAX_SCAN_PRODUCTS", 2)
    engine, _, _ = made()
    scan = engine.catalog_scan()
    for call in (scan.products, lambda: scan.read(ACS5_2023)):
        with pytest.raises(MetadataUnavailableError) as caught:
            call()
        assert "more than 2 entries" in caught.value.issues[0].message and not caught.value.retryable


def test_a_failed_document_raises_for_that_read_only_and_is_not_remembered(made):
    engine, service, _ = made()
    variables = path_of(ACS5_2023, "variables.json")
    service.script(variables, not_found())
    with engine.catalog_scan() as scan:
        with pytest.raises(MetadataUnavailableError) as caught:
            scan.read(ACS5_2023)
        assert caught.value.issues[0].code == "metadata.unavailable" and not caught.value.retryable
        assert len(scan.read(ACS5_2022).variables) > 0  # another product reads
        assert len(scan.read(ACS5_2023).variables) == 78  # the same product reads again
    assert service.count(variables) == 2


def test_a_failure_that_may_pass_is_retried_as_the_catalog_retries(made):
    engine, service, _ = made()
    groups = path_of(ACS5_2023, "groups.json")
    service.script(groups, status(503), status(503))
    with engine.catalog_scan() as scan:
        assert [g.name for g in scan.read(ACS5_2023).groups] == ["B01001"]
    assert service.count(groups) == 3


# --------------------------------------------------------------------------
# Parity with the catalog
# --------------------------------------------------------------------------


def _same_as_catalog(scan, cat, products):
    for ref in products:
        batch = scan.read(ref)
        assert batch.product == next(r for r in cat.products() if r.ref == ref)
        assert batch.levels == cat.levels(ref)
        assert batch.groups == cat.groups(ref)
        assert batch.variables == cat.variables(ref)


def test_every_recorded_product_reads_as_the_catalog_reads_it(made):
    engine, _, _ = made(serve_recorded(MetadataService()))
    cat, _, _ = catalog(serve_recorded(MetadataService()))
    with engine.catalog_scan() as scan:
        _same_as_catalog(scan, cat, RECORDED_PRODUCTS)
    cat.close()


def test_every_product_of_the_fake_service_reads_as_the_catalog_reads_it(made):
    engine, _, _ = made()
    cat, _, _ = catalog()
    with engine.catalog_scan() as scan:
        _same_as_catalog(scan, cat, [r.ref for r in scan.products()])
    cat.close()


# --------------------------------------------------------------------------
# Memory: a scan keeps nothing it has returned
# --------------------------------------------------------------------------


def _twenty_products() -> MetadataService:
    service = MetadataService()
    refs = [ProductRef(dataset=f"test/p{i:02d}", vintage=2023) for i in range(20)]
    service.serve("/data.json", document({"dataset": [
        {"c_vintage": 2023, "c_dataset": ref.dataset.split("/"), "c_isAggregate": True, "title": str(ref)} for ref in refs]}))
    for k, ref in enumerate(refs):
        service.serve(path_of(ref, "geography.json"), document({"fips": [{"name": "state", "geoLevelDisplay": "040"}]}))
        service.serve(path_of(ref, "groups.json"), document({"groups": [{"name": f"G{k}", "description": "A group"}]}))
        service.serve(path_of(ref, "variables.json"), document({"variables": {
            f"V{k}_{n:03d}": {"label": f"Estimate {n}", "group": f"G{k}", "predicateType": "int"} for n in range(50)}}))
    service.refs = refs
    return service


def _live_records() -> int:
    gc.collect()
    kinds = (VariableRecord, LevelRecord, GroupRecord, ProductBatch)
    return sum(1 for o in gc.get_objects() if isinstance(o, kinds))


def test_twenty_reads_in_a_row_hold_no_more_after_the_twentieth_than_after_the_first(made):
    service = _twenty_products()
    engine, _, _ = made(service)
    cat = engine.catalog
    scan = engine.catalog_scan()
    scan.products()
    gone = []
    held = []
    for n, ref in enumerate(service.refs):
        batch = scan.read(ref)
        assert len(batch.variables) == 50 and batch.product.ref == ref
        gone.append(weakref.ref(batch))
        del batch
        assert _idle(engine)
        held.append((_live_records(), len(cat._current.values), len(scan.__dict__), len(scan.products())))
    assert held[-1] == held[0]
    assert held[0][1] == 0  # the catalog holds no document of the scan's
    gc.collect()
    assert all(r() is None for r in gone)
    scan.close()


# --------------------------------------------------------------------------
# One bulk read at a time across the engine; cancellation and close
# --------------------------------------------------------------------------


def test_the_reads_activity_and_sends_are_on_the_engines_register(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    scan.products()
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    reader = Caller(scan.read, ACS5_2023)
    reader.start()
    try:
        assert gate.wait_entered(WAIT)
        fetch, send = engine.supervisor.snapshot()
        assert (fetch.kind, fetch.name, fetch.state) == ("fetch", SCAN, "running") and fetch.thread.name == SCAN
        assert (send.kind, send.name) == ("send", SEND) and engine.sends_in_flight == 1
    finally:
        gate.release()
    assert reader.outcome()[1] is None
    assert _idle(engine)


def test_a_second_read_waits_for_the_first_to_return_even_when_the_first_was_cancelled(made):
    engine, service, _ = made()
    first_scan, second_scan = engine.catalog_scan(), engine.catalog_scan()
    first_scan.products()
    second_scan.products()
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    token = CancelToken()
    first = Caller(first_scan.read, ACS5_2023, cancel=token)
    second = Caller(second_scan.read, ACS5_2022)
    first.start()
    try:
        assert gate.wait_entered(WAIT)
        second.start()
        assert until(lambda: scan_module.waiting_reads(engine.supervisor) == 1)
        assert _sent_to(service, ACS5_2022) == 0
        token.cancel()
        value, error = first.outcome(timeout=2.0)
        assert isinstance(error, OperationCancelled) and value is None
        # The cancelled read's send lingers and keeps its place; the second still waits.
        assert engine.supervisor.names() == (SCAN, SEND)
        assert scan_module.waiting_reads(engine.supervisor) == 1 and _sent_to(service, ACS5_2022) == 0
    finally:
        gate.release()
    value, error = second.outcome()
    assert error is None and value.product.ref == ACS5_2022
    paths = [p for p, _ in service.requests()]
    assert paths.index(path_of(ACS5_2023, "variables.json")) < paths.index(path_of(ACS5_2022, "geography.json"))
    assert _idle(engine)
    # The first scan stays usable after a cancelled read.
    assert len(first_scan.read(ACS5_2023).variables) == 78


def test_a_read_waiting_its_turn_can_be_cancelled(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    scan.products()
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    first = Caller(scan.read, ACS5_2023)
    token = CancelToken()
    second = Caller(scan.read, ACS5_2022, cancel=token)
    first.start()
    try:
        assert gate.wait_entered(WAIT)
        second.start()
        assert until(lambda: scan_module.waiting_reads(engine.supervisor) == 1)
        token.cancel()
        assert isinstance(second.outcome(timeout=2.0)[1], OperationCancelled)
        assert scan_module.waiting_reads(engine.supervisor) == 0 and _sent_to(service, ACS5_2022) == 0
    finally:
        gate.release()
    assert first.outcome()[1] is None


class _Polled:
    """A token without subscription: only ``cancelled``."""

    def __init__(self):
        self.cancelled = False


def test_a_token_that_cannot_notify_is_looked_at_while_waiting(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    scan.products()
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    polled = _Polled()
    reader = Caller(scan.read, ACS5_2023, cancel=polled)
    reader.start()
    try:
        assert gate.wait_entered(WAIT)
        polled.cancelled = True
        assert isinstance(reader.outcome(timeout=2.0)[1], OperationCancelled)
    finally:
        gate.release()
    assert _idle(engine)
    with pytest.raises(OperationCancelled):
        scan.read(ACS5_2023, cancel=polled)  # cancelled before it began


def test_the_scans_own_token_ends_every_read_of_the_scan(made):
    engine, service, _ = made()
    token = CancelToken()
    scan = engine.catalog_scan(cancel=token)
    scan.products()
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    reader = Caller(scan.read, ACS5_2023)
    reader.start()
    try:
        assert gate.wait_entered(WAIT)
        token.cancel()
        assert isinstance(reader.outcome(timeout=2.0)[1], OperationCancelled)
    finally:
        gate.release()
    with pytest.raises(OperationCancelled):
        scan.read(ACS5_2022)
    assert _idle(engine)


def test_close_of_the_engine_names_and_cancels_a_read_and_the_scan_is_refused_after(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    scan.products()
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    reader = Caller(scan.read, ACS5_2023)
    reader.start()
    try:
        assert gate.wait_entered(WAIT)
        left = engine.close(0.2)
        assert left == (SCAN, SEND)  # named while its send is on the wire
        assert isinstance(reader.outcome(timeout=2.0)[1], OperationCancelled)
    finally:
        gate.release()
    assert until(lambda: engine.supervisor.state == "closed")
    assert scan.cancel.cancelled  # the scan's token follows the engine's close
    for call in (scan.products, lambda: scan.read(ACS5_2023)):
        with pytest.raises(RunStateError) as caught:
            call()
        assert caught.value.issues[0].code == "run.bad_state"
    with pytest.raises(RunStateError):
        engine.catalog_scan()


def test_close_of_the_engine_wakes_a_read_waiting_its_turn(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    scan.products()
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    first = Caller(scan.read, ACS5_2023)
    second = Caller(scan.read, ACS5_2022)
    first.start()
    try:
        assert gate.wait_entered(WAIT)
        second.start()
        assert until(lambda: scan_module.waiting_reads(engine.supervisor) == 1)
        engine.close(0.05)
        assert isinstance(second.outcome(timeout=2.0)[1], RunStateError)
        assert isinstance(first.outcome(timeout=2.0)[1], OperationCancelled)
    finally:
        gate.release()
    assert until(lambda: engine.supervisor.state == "closed") and _sent_to(service, ACS5_2022) == 0


def test_a_closed_scan_is_refused(made):
    engine, _, _ = made()
    scan = engine.catalog_scan()
    scan.read(ACS5_2023)
    scan.close()
    scan.close()  # safe to repeat
    assert scan.closed and repr(scan) == "CatalogScan(closed)"
    with pytest.raises(RunStateError) as caught:
        scan.read(ACS5_2023)
    assert caught.value.issues[0].code == "run.bad_state" and "scan" in caught.value.issues[0].message
    with pytest.raises(RunStateError):
        scan.products()


def test_a_scan_takes_its_place_under_the_engines_limit_on_sends(made):
    engine, service, _ = made(max_in_flight=1)
    cat = engine.catalog
    cat.products()
    scan = engine.catalog_scan()
    scan.products()
    gate = service.hold(path_of(ACS5_2023, "groups.json"))
    holder = Caller(cat.groups, ACS5_2023)  # the catalog's fetch holds the one place
    reader = Caller(scan.read, ACS5_2022)
    holder.start()
    try:
        assert gate.wait_entered(WAIT)
        reader.start()
        assert until(lambda: "cendat-fetch-scan-acs/acs5@2022" in engine.supervisor.names())
        assert _sent_to(service, ACS5_2022) == 0 and engine.sends_in_flight == 1
    finally:
        gate.release()
    assert holder.outcome()[1] is None and reader.outcome()[1] is None


# --------------------------------------------------------------------------
# Keys
# --------------------------------------------------------------------------


def test_no_key_in_any_request_of_the_scan_nor_in_any_error(made):
    engine, service, transport = made()
    with engine.catalog_scan() as scan:
        scan.read(ACS5_2023)
        with pytest.raises(QueryError) as keyed:
            scan.read(ProductRef(dataset=f"acs/{TEST_KEY}", vintage=2023))
        assert keyed.value.issues[0].code == "query.contains_key"
        service.script(path_of(ACS5_2022, "geography.json"), not_found())
        with pytest.raises(MetadataUnavailableError) as failed:
            scan.read(ACS5_2022)
        with pytest.raises(SelectionError) as unknown:
            scan.read(ProductRef(dataset="acs/acs1", vintage=2023))
    for error in (keyed.value, failed.value, unknown.value):
        assert TEST_KEY not in str(error) and TEST_KEY not in repr(error.issues)
    assert all(TEST_KEY not in url and "key=" not in url for _, url in service.requests())
    assert all(not s.keyed for s in transport.sends())


# --------------------------------------------------------------------------
# Made directly, and by an engine that cannot offer one
# --------------------------------------------------------------------------


def test_a_scan_made_directly_over_a_catalog_and_its_refusals():
    cat, service, _ = catalog()
    with CatalogScan(cat) as scan:
        assert scan.read(ACS5_2023).product.ref == ACS5_2023
        assert repr(scan) == "CatalogScan(open)"
    with pytest.raises(TypeError):
        CatalogScan(object())
    with pytest.raises(MetadataUnavailableError):
        CatalogScan(cat, supervisor=Supervisor(4))  # not the engine's register
    assert cat.close() == ()


def test_an_engine_whose_catalog_reads_no_service_offers_no_scan():
    engine = ReferenceEngine(Scenario())
    try:
        with pytest.raises(MetadataUnavailableError):
            engine.catalog_scan()
    finally:
        engine.close()


def test_a_catalog_on_a_register_of_its_own_is_refused_by_the_engine():
    cat, _, transport = catalog()
    from cendat.engine.catalog_source import CatalogMetadata
    from cendat.engine.core import CoreEngine

    engine = CoreEngine(CatalogMetadata(cat), cat, transport, Credential(TEST_KEY), clock=VirtualClock())
    try:
        with pytest.raises(MetadataUnavailableError):
            engine.catalog_scan()
    finally:
        engine.close()
        cat.close()
    assert isinstance(cat, MetadataCatalog)


def test_closing_the_scan_during_a_read_ends_it_and_its_send_still_returns(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    scan.products()
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    reader = Caller(scan.read, ACS5_2023)
    reader.start()
    try:
        assert gate.wait_entered(WAIT)
        scan.close()
        error = reader.outcome(timeout=2.0)[1]
        assert isinstance(error, RunStateError) and "scan" in error.issues[0].message
        assert engine.supervisor.names() == (SCAN, SEND)  # it lingers until its send returns
    finally:
        gate.release()
    assert _idle(engine)


def test_two_callers_of_the_directory_at_once_share_one_read(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    gate = service.hold("/data.json")
    callers = [Caller(scan.products), Caller(scan.read, ACS5_2023)]
    for c in callers:
        c.start()
    try:
        assert gate.wait_entered(WAIT)
        assert until(lambda: service.count("/data.json") == 1)
    finally:
        gate.release()
    (products, error), (batch, other) = (c.outcome() for c in callers)
    assert error is None and other is None and batch.product in products
    assert service.count("/data.json") == 1


def test_an_interruption_while_a_read_starts_ends_it_and_frees_the_turn(made, monkeypatch):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    scan.products()
    cat = engine.catalog
    real = cat._start

    def interrupted(fetch, work):
        raise KeyboardInterrupt

    monkeypatch.setattr(cat, "_start", interrupted)
    with pytest.raises(KeyboardInterrupt):
        scan.read(ACS5_2023)
    monkeypatch.setattr(cat, "_start", real)
    assert scan_module.waiting_reads(engine.supervisor) == 0
    assert len(scan.read(ACS5_2023).variables) == 78


# --------------------------------------------------------------------------
# A variable list's records, an entry at a time
# --------------------------------------------------------------------------


class _Entry(dict):
    """An entry of a variable list that a weak reference can follow."""


def test_the_scan_builds_the_records_an_entry_at_a_time_and_lets_each_entry_go(monkeypatch):
    from cendat.engine.catalog import parse_variables

    def entries():
        return [(f"V{n:03d}", _Entry(label=f"Label {n}", group="N/A", attributes="V000" if n else None))
                for n in range(30)]

    given = entries()
    alive = [weakref.ref(details) for _, details in given]
    seen = []
    real = scan_module.variable_record

    def watched(product, name, details):
        seen.append(sum(1 for r in alive if r() is not None))
        return real(product, name, details)

    monkeypatch.setattr(scan_module, "variable_record", watched)
    records = scan_module._variables_from(ACS5_2023, given)
    # When the k-th record is built, the entries before it have been let go.
    assert seen == [30 - k for k in range(30)] and given == [] and all(r() is None for r in alive)
    assert records == parse_variables(ACS5_2023, {"variables": dict(entries())})
    assert scan_module._variables_from(ACS5_2023, []) == ()  # a list without variables


def test_an_entry_without_the_expected_shape_fails_as_the_catalog_fails():
    from cendat.engine.catalog import parse_variables

    document = {"variables": {"A": {"label": "a"}, "B": {"label": 7}, "C": {}}}
    with pytest.raises(MetadataUnavailableError) as catalogs:
        parse_variables(ACS5_2023, document)
    with pytest.raises(MetadataUnavailableError) as scans:
        scan_module._variables_from(ACS5_2023, scan_module._entries_of(ACS5_2023, document))
    assert scans.value.issues == catalogs.value.issues
    for bad in ({"variables": []}, [], {"variables": {f"V{n}": {"label": "x"} for n in range(3)}}):
        try:
            parse_variables(ACS5_2023, bad)
        except MetadataUnavailableError as exc:
            with pytest.raises(MetadataUnavailableError) as caught:
                scan_module._entries_of(ACS5_2023, bad)
            assert caught.value.issues == exc.issues


# --------------------------------------------------------------------------
# Through the real HTTP transport; closing around an idle scan; the gaps
# --------------------------------------------------------------------------


def test_a_scan_through_the_real_http_transport_reads_as_the_catalog_reads():
    from cendat.testing.http import http_transport

    service = MetadataService()
    clock = VirtualClock()
    transport = http_transport(service, clock=clock)[0]
    engine = create_engine(Credential(TEST_KEY), transport=transport, clock=clock)
    cat, _, _ = catalog(http=True)
    try:
        service.script(path_of(ACS5_2022, "groups.json"), status(503))
        with engine.catalog_scan() as scan:
            _same_as_catalog(scan, cat, [ACS5_2023, ACS5_2022, LISTED, MICRO])
            service.script(path_of(ACS5_2023, "variables.json"), not_found())
            with pytest.raises(MetadataUnavailableError):
                scan.read(ACS5_2023)
        assert service.count(path_of(ACS5_2022, "groups.json")) == 2  # retried once
        assert all("key=" not in url for _, url in service.requests())
    finally:
        assert engine.close(WAIT) == ()
        transport.close()
        cat.close()


def test_an_idle_scan_and_an_unused_one_are_refused_once_the_engine_closes(made):
    engine, _, _ = made()
    used = engine.catalog_scan()
    used.read(ACS5_2023)
    unused = engine.catalog_scan()
    assert engine.close(WAIT) == ()
    for scan in (used, unused):
        for call in (scan.products, lambda scan=scan: scan.read(ACS5_2023)):
            with pytest.raises(RunStateError) as caught:
                call()
            assert caught.value.issues[0].code == "run.bad_state"
            assert caught.value.issues[0].message == "This engine has been closed."
        assert scan.cancel.cancelled


class _Counted:
    """A token that cannot notify and counts how often it is looked at."""

    def __init__(self):
        self.looks = 0

    @property
    def cancelled(self):
        self.looks += 1
        return False


def test_a_second_caller_waits_for_the_directory_the_first_is_reading(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    gate = service.hold("/data.json")
    first = Caller(scan.products)
    first.start()
    counted = _Counted()
    second = Caller(scan.products, cancel=counted)
    try:
        assert gate.wait_entered(WAIT)
        second.start()
        # Looked at again and again: the second caller waits its turn at the directory.
        assert until(lambda: counted.looks > 5)
        assert service.count("/data.json") == 1
    finally:
        gate.release()
    assert first.outcome()[0] is second.outcome()[0] and service.count("/data.json") == 1


def test_a_read_cancelled_while_a_document_is_on_the_wire_sends_nothing_after_it(made):
    engine, service, _ = made()
    scan = engine.catalog_scan()
    scan.products()
    gate = service.hold(path_of(ACS5_2023, "geography.json"))
    token = CancelToken()
    reader = Caller(scan.read, ACS5_2023, cancel=token)
    reader.start()
    try:
        assert gate.wait_entered(WAIT)
        token.cancel()
        assert isinstance(reader.outcome(timeout=2.0)[1], OperationCancelled)
    finally:
        gate.release()
    assert _idle(engine)
    assert service.count(path_of(ACS5_2023, "groups.json")) == 0
    assert service.count(path_of(ACS5_2023, "variables.json")) == 0


def test_closing_a_scan_whose_read_waits_its_turn_ends_the_wait(made):
    engine, service, _ = made()
    holder, waiting = engine.catalog_scan(), engine.catalog_scan()
    holder.products()
    waiting.products()
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    first = Caller(holder.read, ACS5_2023)
    second = Caller(waiting.read, ACS5_2022)
    first.start()
    try:
        assert gate.wait_entered(WAIT)
        second.start()
        assert until(lambda: scan_module.waiting_reads(engine.supervisor) == 1)
        waiting.close()
        error = second.outcome(timeout=2.0)[1]
        assert isinstance(error, RunStateError) and "scan" in error.issues[0].message
        assert scan_module.waiting_reads(engine.supervisor) == 0
    finally:
        gate.release()
    assert first.outcome()[1] is None and _sent_to(service, ACS5_2022) == 0


def test_the_documented_way_to_let_a_batch_go_in_pieces_leaves_nothing_alive(made):
    # The records are slotted and take no weak reference: the batch does,
    # and the live records are counted.
    engine, _, _ = made()
    with engine.catalog_scan() as scan:
        scan.products()
        before = _live_records()
        batch = scan.read(ACS5_2023)
        assert _idle(engine)
        gone = weakref.ref(batch)
        records = list(batch.variables)
        del batch
        assert gone() is None and len(records) == 78
        while records:
            del records[-10:]
        assert _live_records() == before
