"""The engine over the catalog-backed metadata source: the facts read once
per run with the caller's cancel token, the generation they were read from
recorded on what the run made, no metadata request of the engine's own, and
listings that ask for a column the product has.

Each engine here is assembled by hand (a :class:`MetadataCatalog` over the
fake services, :class:`CatalogMetadata` over it, the engine over both), the
way ``create_engine`` assembles it, so that what is tested is the engine's
use of the source. The interleavings are set up with the fake transport's
holds (a fault that stalls a send until it is lifted) and gates; no test
waits on time it does not control."""

import collections
import threading

import pytest

from cendat.contracts import (
    Clause,
    EngineSettings,
    Group,
    MetadataUnavailableError,
    OperationCancelled,
    Options,
    Query,
    RunSettings,
    RunState,
    RunStateError,
    Target,
    Variables,
)
from cendat.engine import Credential
from cendat.engine.catalog import MetadataCatalog
from cendat.engine.catalog_source import CatalogMetadata
from cendat.engine.clock import VirtualClock
from cendat.engine.core import CoreEngine
from cendat.testing import TEST_KEY
from cendat.testing.fake_api import FakeCensusAPI
from cendat.testing.harness import Fault
from cendat.testing.transport import FakeTransport
from cendat.testing.world import ACS5_2023, COUNTY, GROUP, World, case_query

WAIT = 30.0
#: How long a test lets a run that must end promptly take, at most.
PROMPT = 5.0


class Assembly:
    """An engine over a catalog over the fake services, and the pieces."""

    def __init__(self, world=None, settings=EngineSettings()):
        self.clock = VirtualClock()
        self.api = FakeCensusAPI(world or World())
        self.transport = FakeTransport(self.api, clock=self.clock)
        key = Credential(TEST_KEY)
        self.catalog = MetadataCatalog(self.transport, settings=RunSettings(retries=1), clock=self.clock, credential=key)
        self.engine = CoreEngine(CatalogMetadata(self.catalog), self.catalog, self.transport, key, settings=settings,
                                 clock=self.clock)
        self.results = []

    def run(self, query, **kwargs):
        result = self.engine.start(query, **kwargs).result(timeout=WAIT)
        self.results.append(result)
        return result

    def sends_of(self, run_id):
        return [s for s in self.transport.sends() if s.run == run_id]

    def close(self):
        self.transport.lift_all()
        for result in self.results:
            result.close()
        left = self.engine.close(5)
        self.catalog.close()
        assert left == ()


@pytest.fixture
def assembly():
    made = []

    def make(**kwargs):
        a = Assembly(**kwargs)
        made.append(a)
        return a

    yield make
    for a in made:
        a.close()


def _counties(*states, measures=("B01001_001E", "B01001_002E", "B01001_003E")):
    return Query(targets=(Target(product=ACS5_2023, level=COUNTY, measures=Variables(names=measures)),),
                 scope=(Clause(where={"state": list(states)}),), options=Options(names=True))


# --------------------------------------------------------------------------
# The facts: read once, with the caller's cancel token
# --------------------------------------------------------------------------


class _Recording:
    """A metadata source that records the cancel token of every facts()
    call."""

    def __init__(self, source):
        self._source = source
        self.calls = []

    def __getattr__(self, name):
        return getattr(self._source, name)

    def facts(self, query, *, cancel=None):
        self.calls.append(cancel)
        return self._source.facts(query, cancel=cancel)


def test_every_caller_reads_the_facts_once_with_its_cancel_token(assembly):
    a = assembly()
    recording = _Recording(a.engine._metadata)
    a.engine._metadata = recording
    plan = a.engine.plan(case_query("counties"))
    run = a.engine.start(case_query("counties"))
    run.result(timeout=WAIT).close()
    a.engine.start(plan).result(timeout=WAIT).close()  # a plan keeps the facts it was made from
    assert len(recording.calls) == 2 and all(c is not None for c in recording.calls)
    failing = a.transport.inject(Fault("data", "fail", path={"state": "44"}))
    first = a.run(case_query("counties"))
    failing.lift()
    recording.calls.clear()
    retried = a.engine.retry(first).result(timeout=WAIT)
    a.results.append(retried)
    assert retried.complete and len(recording.calls) == 1 and recording.calls[0] is not None


def test_a_cancel_while_the_facts_are_read_ends_a_run_cancelled_at_once(assembly):
    a = assembly()
    held = a.transport.inject(Fault("metadata", "stall"))
    run = a.engine.start(case_query("counties"))
    assert held.wait_entered(WAIT)
    run.cancel()
    assert run.wait(PROMPT), "a run cancelled while its facts were read did not end"
    result = run.result(timeout=WAIT)
    a.results.append(result)
    assert run.state == RunState.CANCELLED and result[0].n_rows == 0 and not result.complete
    assert not result.resolution.finished and [f.kind for f in result.failures] == ["cancelled"]
    assert a.sends_of(run.id) == []
    # Only the catalog's fetch is still out, and it is the catalog's: the
    # run's own entries have ended.
    assert all(n.startswith(("cendat-fetch-", "cendat-send-fetch-")) for n in a.catalog.supervisor.names())
    held.lift()


def test_a_cancel_while_a_preview_reads_the_facts_raises_cancelled(assembly):
    from cendat.engine import CancelToken

    a = assembly()
    held = a.transport.inject(Fault("metadata", "stall"))
    token = CancelToken()
    outcome = []
    caller = threading.Thread(target=lambda: outcome.append(_call(a.engine.plan, case_query("counties"), cancel=token)),
                              name="test-preview")
    caller.start()
    try:
        assert held.wait_entered(WAIT)
        token.cancel()
        caller.join(PROMPT)
        assert not caller.is_alive(), "a preview cancelled while its facts were read did not return"
        assert isinstance(outcome[0], OperationCancelled) and outcome[0].codes == ("operation.cancelled",)
        assert not [n for n in a.engine.supervisor.names() if n.startswith("cendat-plan-")]
    finally:
        held.lift()
        caller.join(WAIT)


def test_closing_the_engine_while_a_preview_reads_the_facts_refuses_the_preview(assembly):
    a = assembly()
    held = a.transport.inject(Fault("metadata", "stall"))
    outcome = []
    caller = threading.Thread(target=lambda: outcome.append(_call(a.engine.plan, case_query("counties"))),
                              name="test-preview")
    caller.start()
    try:
        assert held.wait_entered(WAIT)
        assert a.engine.close(PROMPT) == ()
        caller.join(PROMPT)
        assert isinstance(outcome[0], RunStateError) and outcome[0].codes == ("run.bad_state",)
    finally:
        held.lift()
        caller.join(WAIT)


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - returned to the test
        return exc


# --------------------------------------------------------------------------
# The generation: the facts', recorded on everything the run made
# --------------------------------------------------------------------------


def test_each_run_records_the_generation_its_facts_were_read_from(assembly):
    a = assembly()
    first = a.run(case_query("counties"))
    assert first.catalog_generation == 1
    assert a.catalog.refresh() == 2
    second = a.run(case_query("counties"))
    assert second.catalog_generation == 2 and second.complete


def test_a_refresh_during_a_run_does_not_change_that_runs_generation(assembly):
    a = assembly()
    held = a.transport.inject(Fault("lookup", "stall", times=1))
    run = a.engine.start(case_query("tracts"))  # lists the counties of the listed product first
    assert held.wait_entered(WAIT)
    assert a.catalog.refresh() == 2  # after the run read its facts, before it plans
    held.lift()
    result = run.result(timeout=WAIT)
    a.results.append(result)
    assert result.complete
    assert result.catalog_generation == 1 and run.plan().catalog_generation == 1
    assert a.run(case_query("tracts")).catalog_generation == 2


def test_a_retry_reads_no_metadata_beside_its_facts(assembly):
    """The retry's check of its scope takes the group's members and the
    columns from the retry's facts, read from one generation; nothing is
    read from the catalog itself, unpinned."""
    a = assembly()
    unpinned = collections.Counter()
    for name in ("products", "group_schema", "variables", "levels", "groups", "identifiers"):
        method = getattr(a.catalog, name)

        def spy(*args, _name=name, _method=method, **kwargs):
            unpinned[_name] += 1
            return _method(*args, **kwargs)

        setattr(a.catalog, name, spy)
    query = Query(targets=(Target(product=ACS5_2023, level=COUNTY, measures=Group(name=GROUP)),),
                  scope=(Clause(where={"state": ["10", "44"]}),))
    failing = a.transport.inject(Fault("data", "fail", path={"state": "44"}))
    first = a.run(query)
    failing.lift()
    assert not first.complete
    a.catalog.refresh()
    retried = a.engine.retry(first).result(timeout=WAIT)
    a.results.append(retried)
    assert retried.complete and retried.catalog_generation == 2
    assert unpinned == collections.Counter(), dict(unpinned)


# --------------------------------------------------------------------------
# No second metadata request
# --------------------------------------------------------------------------


def _by_endpoint(sends):
    """The requests on the wire by who sent them (the catalog or a run) and
    by endpoint: a metadata document by its last part, a data request by
    what it was for."""
    out = collections.Counter()
    for s in sends:
        who = "catalog" if s.run == "catalog" else "run"
        what = s.url.split("?")[0].rsplit("/", 1)[-1] if s.endpoint == "metadata" else s.kind
        out[(who, what)] += 1
    return out


def test_an_aggregate_query_sends_no_metadata_request_of_the_engines_own(assembly):
    a = assembly()
    result = a.run(_counties("44"))
    assert result.complete
    counts = _by_endpoint(a.transport.sends())
    # The product list, its levels, its variables (the measures are checked
    # against them), and its groups and first group's document (whether it
    # offers NAME, for the names option): each once.
    assert counts == collections.Counter({("catalog", "data.json"): 1, ("catalog", "geography.json"): 1,
                                          ("catalog", "variables.json"): 1, ("catalog", "groups.json"): 1,
                                          ("catalog", "B01001.json"): 1, ("run", "data"): 1}), dict(counts)
    # Every metadata document was read once, by the catalog, for this
    # generation: a second run reads none.
    result = a.run(_counties("44"))
    assert _by_endpoint(a.sends_of(result.run_id)) == collections.Counter({("run", "data"): 1})


def test_a_metadata_failure_reaches_the_run_from_the_facts(assembly):
    a = assembly()
    a.transport.inject(Fault("metadata", "fail_final"))
    run = a.engine.start(_counties("44"))
    assert run.wait(WAIT) and run.state == RunState.FAILED
    with pytest.raises(MetadataUnavailableError) as caught:
        run.result(timeout=WAIT)
    assert caught.value.codes == ("metadata.unavailable",)
    assert a.sends_of(run.id) == []  # the engine sent nothing of its own
    with pytest.raises(MetadataUnavailableError):
        a.engine.plan(_counties("44"))


def test_a_metadata_reply_over_the_catalogs_ceiling_is_a_metadata_failure(assembly):
    """The catalog reads the metadata under its own settings, not the
    run's: a document over the catalog's ceiling is a metadata failure,
    not a plan limit, and the run's own ceiling does not apply to it."""
    a = assembly()
    a.catalog._settings = RunSettings(retries=1, budgets=RunSettings().budgets.__class__(reply_bytes=64))
    run = a.engine.start(_counties("44"))
    assert run.wait(WAIT) and run.state == RunState.FAILED
    with pytest.raises(MetadataUnavailableError) as caught:
        run.result(timeout=WAIT)
    assert "reply_too_large" in caught.value.issues[0].message


# --------------------------------------------------------------------------
# Listings ask for a column the product has
# --------------------------------------------------------------------------


def _lookups(a, run_id):
    return [s for s in a.sends_of(run_id) if s.kind == "lookup"]


def test_a_listing_of_a_product_without_names_asks_for_a_column_it_has(assembly):
    from cendat.testing.world import UNNAMED, expected_answer

    from . import acceptance as A

    a = assembly()
    query = case_query("tracts_unnamed")
    result = a.run(query)
    lookups = _lookups(a, result.run_id)
    assert lookups and all(s.product == UNNAMED and s.columns == ("GEO_ID",) and s.status == 200 for s in lookups)
    A.check_result(result, expected_answer(a.api.world, "tracts_unnamed", query), final=True)
    A.check_trace(result, a.transport.sends())


def test_a_microdata_listing_names_each_place_once_per_record(assembly):
    from cendat.testing.world import GEOGRAPHY, MICRO, REPEATED, expected_answer

    from . import acceptance as A

    repeat = 40
    world = World(repeated=frozenset((s,) for s in GEOGRAPHY) | REPEATED, repeat=repeat)
    a = assembly(world=world)
    query = Query(targets=(Target(product=MICRO, level=COUNTY, measures=Variables(names=("P0001",))),),
                  scope=(Clause(where=()),), options=Options(names=True))
    result = a.run(query)
    (listing,) = _lookups(a, result.run_id)
    header, rows = listing.reply
    states = [r[header.index("state")] for r in rows]
    # One row for every record: each state named once per record it holds.
    assert len(rows) == repeat * len(GEOGRAPHY) and sorted(set(states)) == sorted(GEOGRAPHY)
    (record,) = [r for r in result.coverage.work if r.work.kind == "lookup"]
    assert record.found == tuple(sorted(GEOGRAPHY)) and record.attempts[0].bytes == listing.nbytes
    A.check_result(result, expected_answer(world, "micro-states", query), final=True)
    A.check_trace(result, a.transport.sends())


def test_the_lookup_check_reads_the_codes_whatever_the_column():
    from cendat.contracts import ALL, Request
    from cendat.engine.checks import ReplyProblem, check_lookup

    request = Request(endpoint="data", product=ACS5_2023, get=("GEO_ID",), for_=("county", ALL), in_=(("state", ("44",)),))
    header = ("GEO_ID", "state", "county")
    rows = [("0500000US44003", "44", "003"), ("0500000US44001", "44", "001")]
    assert check_lookup(header, rows, request) == ("001", "003")
    repeated = rows + rows[:1] * 5
    assert isinstance(check_lookup(header, repeated, request), ReplyProblem)
    assert check_lookup(header, repeated, request, one_per_place=False) == ("001", "003")
    # Every row is still checked: a null code, or a column not asked for.
    assert isinstance(check_lookup(header, repeated + [("x", "44", None)], request, one_per_place=False), ReplyProblem)
    assert isinstance(check_lookup(("NAME", "state", "county"), repeated, request, one_per_place=False), ReplyProblem)


def test_the_facts_name_the_listing_column_of_each_parent_a_clause_leaves_open(assembly):
    from cendat.contracts import LevelRef
    from cendat.testing.world import LISTED, MICRO, TRACT, UNNAMED

    a = assembly()
    source = a.engine._metadata

    def facts(product, level, where, measures=("B01001_001E",)):
        query = Query(targets=(Target(product=product, level=level, measures=Variables(names=measures)),),
                      scope=(Clause(where=where),))
        return source.facts(query).targets[0]

    assert facts(UNNAMED, TRACT, {"state": "44"}).listing_columns == (("county", "GEO_ID"),)
    assert facts(UNNAMED, TRACT, {"state": "44"}).listing_column("county") == "GEO_ID"
    assert facts(LISTED, TRACT, {"state": "44"}).listing_columns == (("county", "NAME"),)
    # A parent every clause names is never listed: no column is read for it.
    assert facts(LISTED, TRACT, {"state": "44", "county": "001"}).listing_columns == ()
    micro = facts(MICRO, LevelRef(name="county", sumlev="050", requires=("state",)), (), measures=("P0001",))
    assert micro.listing_columns == (("state", "NAME"),) and micro.microdata is True


def test_the_scenario_catalog_answers_what_the_catalog_answers_before_a_run():
    from cendat.contracts import LevelRef, QueryError, SelectionError
    from cendat.testing.catalog import ScenarioCatalog
    from cendat.testing.world import LISTED, TRACT, UNNAMED
    from cendat.testing.world_case import world_scenario

    catalog = ScenarioCatalog(world_scenario(World()))
    assert catalog.level_record(LISTED, TRACT).wildcard == ()
    assert catalog.parent_level(LISTED, TRACT, "county") == COUNTY
    assert catalog.parent_level(LISTED, TRACT, "state") == LevelRef(name="state", sumlev="040", requires=())
    assert catalog.listing_column(LISTED, COUNTY) == "NAME"
    assert catalog.listing_column(UNNAMED, COUNTY) == "GEO_ID"
    with pytest.raises(SelectionError):
        catalog.level_record(LISTED, LevelRef(name="block", requires=("state",)))
    with pytest.raises(QueryError):
        catalog.parent_level(LISTED, TRACT, "nation")
    lonely = LevelRef(name="tract", sumlev="140", requires=("place",))
    from cendat.contracts import LevelRecord

    catalog._scenario.levels += (LevelRecord(product=LISTED, level=lonely),)
    assert catalog.parent_level(LISTED, lonely, "place") is None


# --------------------------------------------------------------------------
# A run that is reading its metadata says so
# --------------------------------------------------------------------------


class _Events:
    def __init__(self):
        self.events = []
        self.lock = threading.Lock()
        self.resolving = threading.Event()

    def __call__(self, event):
        from cendat.contracts import PhaseChanged

        with self.lock:
            self.events.append(event)
        if isinstance(event, PhaseChanged) and event.phase == "resolving":
            self.resolving.set()


def _resolving_while_held(a, start):
    """Start a run while the catalog's fetches are held at the transport:
    its state and its delivered phase say it is resolving while the fetch
    is still held; then it completes."""
    held = a.transport.inject(Fault("metadata", "stall"))
    events = _Events()
    run = start(events)
    try:
        assert held.wait_entered(WAIT)
        assert events.resolving.wait(WAIT), "no PhaseChanged('resolving') while the metadata was read"
        assert run.state == RunState.RESOLVING and held.hits >= 1 and not run.state.terminal
    finally:
        held.lift()
    result = run.result(timeout=WAIT)
    a.results.append(result)
    assert result.complete
    return events


def test_a_fresh_run_is_resolving_while_its_metadata_is_read(assembly):
    a = assembly()
    _resolving_while_held(a, lambda events: a.engine.start(case_query("counties"), on_event=events))


def test_a_retry_is_resolving_while_its_metadata_is_read(assembly):
    a = assembly()
    failing = a.transport.inject(Fault("data", "fail", path={"state": "44"}))
    first = a.run(case_query("counties"))
    failing.lift()
    assert not first.complete
    a.catalog.refresh()  # the retry reads its metadata again
    _resolving_while_held(a, lambda events: a.engine.retry(first, on_event=events))
