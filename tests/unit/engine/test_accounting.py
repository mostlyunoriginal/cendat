"""The counted limits: each with one meaning, one account deciding them,
and a plan that states what a run of it can send.

``partitions`` counts the ledger, ``work`` the logical work of an execution
(planned items, joins, what expansion adds; not sends), ``attempts`` every
send of every kind. A plan states what was sent to resolve it, its work by
kind and a ceiling on what a run of it can still send; the run enforces that
ceiling, and a plan the settings cannot afford is refused before anything of
it is sent."""

import threading
import time

import pytest

from cendat.contracts import Budgets, Clause, Options, PlanLimitError, PlanPolicy, Query, RunSettings, RunState
from cendat.contracts.transport import encoded_length
from cendat.engine import Credential
from cendat.engine import planner as P
from cendat.engine import scheduler as scheduler_module
from cendat.testing import ReferenceHarness
from cendat.testing.fake_api import FakeCensusAPI, HttpRequest
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2023, CASE_NAMES, COUNTY, LARGE_2023, LEVELS, SERIES, World, _target, case_query

WAIT = 60


@pytest.fixture
def h():
    harness = ReferenceHarness()
    yield harness
    harness.close()


@pytest.fixture
def accounts(monkeypatch):
    """Every account a run or a preview makes, in order."""
    made = []
    try:
        from cendat.engine import budget as B
    except ImportError:  # an engine without the account: nothing to record
        return made
    real = B.Account.for_budgets.__func__

    def recording(cls, budgets):
        account = real(cls, budgets)
        made.append(account)
        return account

    monkeypatch.setattr(B.Account, "for_budgets", classmethod(recording))
    return made


def run_sends(h, run):
    return [x for x in h.sends() if x.run == run.id]


def limit_notices(result):
    return [n for n in result.notices if n.code == "plan.too_large"]


# --------------------------------------------------------------------------
# The account
# --------------------------------------------------------------------------


def test_the_account_reserves_all_or_nothing_and_names_the_first_that_does_not_fit():
    from cendat.engine import budget as B

    account = B.Account({"work": 3, "attempts": 2})
    refused = account.reserve({"work": 2, "attempts": 3})
    assert not refused and refused.limit == "attempts" and (refused.asked, refused.left) == (3, 2)
    assert account.outstanding() == {} and account.used("work") == 0
    refused = account.reserve({"work": 4, "attempts": 3})
    assert refused.limit == "work"  # the first, in the order given
    with account.reserve({"work": 2, "attempts": 1}) as taken:
        assert taken and account.left("work") == 1 and account.outstanding() == {"work": 2, "attempts": 1}
        taken.commit({"work": 1})
    # What was neither used nor given back is given back at the end.
    assert account.outstanding() == {} and account.used("work") == 1 and account.left("work") == 2
    assert account.charge({"work": 2}) is None and account.left("work") == 0
    assert account.charge({"work": 1}).limit == "work"


def test_a_reservation_settles_no_more_than_it_holds():
    from cendat.engine import budget as B

    account = B.Account({"rows": 10})
    taken = account.reserve({"rows": 4})
    with pytest.raises(ValueError):
        taken.commit({"rows": 5})
    taken.release({"rows": 1})
    taken.commit()
    assert account.used("rows") == 3 and account.outstanding() == {}


def test_a_quantity_with_parts_is_held_to_its_familys_limit_unless_it_has_its_own():
    from cendat.engine import budget as B

    account = B.Account({"features": 2})
    assert account.charge({("features", 0): 2}) is None and account.charge({("features", 1): 2}) is None
    assert account.charge({("features", 0): 1}).limit == "features"
    account.set_limit(("expansion", "w000001"), 3)
    assert account.charge({("expansion", "w000001"): 4}).limit == "expansion"
    assert account.limit(("expansion", "w000002")) is None  # no limit of its own, none for the family


def test_the_account_decides_one_reservation_at_a_time_from_many_threads():
    from cendat.engine import budget as B

    account = B.Account({"attempts": 500})
    granted = []
    start = threading.Barrier(8)

    def take():
        start.wait()
        for _ in range(100):
            if account.charge({"attempts": 1}) is None:
                granted.append(1)

    threads = [threading.Thread(target=take) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(granted) == 500 and account.used("attempts") == 500 and account.outstanding() == {}


def test_the_account_reads_and_gives_back_what_it_counts():
    from cendat.engine import budget as B

    account = B.Account({"features": 5})
    taken = account.reserve({("features", 0): 3})
    assert taken.left == {("features", 0): 3} and account.reserved(("features", 0)) == 3
    taken.commit()
    account.reduce({("features", 0): 1})  # a boundary let go
    assert account.used(("features", 0)) == 2 and account.left(("features", 0)) == 3
    refused = account.reserve({("features", 0): 4})
    assert repr(refused) == "Refused(('features', 0), asked=4, left=3)"
    with pytest.raises(ValueError):
        account.reserve({"features": -1})
    assert account.left("unlimited") is None and account.fits({"unlimited": 10**9}) is None


def test_a_limit_that_is_not_a_setting_is_named_by_its_value_only():
    from cendat.engine import budget as B

    issue = B.limit_issue(B.EXPANSION)
    assert (issue.code, issue.field, issue.path, issue.value) == ("plan.too_large", None, (), "expansion")
    error = B.plan_refusal(B.Refused(B.PLANNED_SENDS, 3, 1))
    (issue,) = error.issues
    assert (issue.path, issue.value) == ((), "planned_sends") and "room for 1" in issue.message
    setting = B.limit_issue("rows", 12)
    assert setting.path == ("budgets", "rows") and "12" in setting.message


def test_the_register_name_of_a_send_names_its_work_or_what_metadata_it_reads():
    from cendat.engine.attempts import send_name

    assert send_name("r-1", None, None, 2) == "cendat-send-r-1-metadata-2"


# --------------------------------------------------------------------------
# The settings
# --------------------------------------------------------------------------


def test_budgets_count_attempts_apart_from_work():
    b = Budgets()
    assert (b.work, b.attempts) == (200_000, 500_000)
    assert Budgets(attempts=1).attempts == 1
    with pytest.raises(Exception) as info:
        Budgets(attempts=0)
    assert [i.path for i in info.value.issues] == [("attempts",)]


def test_the_url_budget_is_accepted_up_to_seven_thousand_bytes():
    assert PlanPolicy().url_budget == 4000 and PlanPolicy(url_budget=7000).url_budget == 7000
    for too_much in (7001, 9000, 100_000):
        with pytest.raises(Exception) as info:
            PlanPolicy(url_budget=too_much)
        assert [i.path for i in info.value.issues] == [("url_budget",)]


# --------------------------------------------------------------------------
# What a request may hold
# --------------------------------------------------------------------------


def test_a_batch_never_holds_more_than_a_thousand_codes_whatever_the_url_budget():
    from cendat.contracts import Partition

    target = _target(LARGE_2023, LEVELS["tract"], ("B00001_001E",))
    codes = tuple(sorted(str(k) for k in range(1, 2501)))
    p = Partition(id="p000001", target=0, clauses=(0,), path=(("state", "06"), ("county", "001")), codes=codes)
    cut = P.batches(target, p, ("B00001_001E",), 7000, key_length=32)
    assert P.MAX_CODES_IN_REQUEST == 1000
    assert max(len(b) for b in cut) <= 1000 and sorted(c for b in cut for c in b) == sorted(codes)
    # Short codes: the URL budget alone would put more in one request.
    request = P.data_request(target, p.path, tuple(cut[0]) + tuple(cut[1][:1]), ("B00001_001E",))
    assert len(cut[0]) == 1000 and encoded_length(request, key_length=32) <= 7000


def _rows(response):
    import json

    return json.loads(response.body)[1:] if response.status == 200 else []


def test_the_fake_service_answers_a_long_list_in_for_from_its_first_999_codes():
    world = World()
    api = FakeCensusAPI(world, max_url_bytes=20_000)  # a URL this long is refused by the real service
    tracts = sorted(p[2] for p in world.places(LARGE_2023, "tract") if p[:2] == ("06", "001"))[:1200]
    base = "https://api.census.gov/data/2023/test/large?get=B00001_001E&in=state:06%20county:001&key=k&for=tract:"
    got = [row[-1] for row in _rows(api(HttpRequest(base + ",".join(tracts))))]
    assert sorted(got) == tracts[:999]
    assert len(_rows(api(HttpRequest(base + ",".join(tracts[:1000]))))) == 1000  # a list of 1,000 is answered whole


def test_the_fake_service_answers_a_long_list_in_in_from_its_first_999_codes():
    api = FakeCensusAPI(World())
    absent = [f"{k:04d}" for k in range(5000, 5999)]  # 999 counties the world does not hold
    base = "https://api.census.gov/data/2023/test/large?get=B00001_001E&for=tract:*&key=k&in=state:06%20county:"
    # County 001 named last: in a list of 1,000 it is answered, in a list of
    # 1,001 it is the code dropped.
    assert {row[-2] for row in _rows(api(HttpRequest(base + ",".join(absent + ["001"]))))} == {"001"}
    assert _rows(api(HttpRequest(base + ",".join(absent + ["0001", "001"])))) == []


# --------------------------------------------------------------------------
# One limit, one meaning
# --------------------------------------------------------------------------


def test_one_attempt_with_boundaries_sends_only_the_metadata_and_refuses_the_plan_naming_attempts(h):
    """With ``attempts=1`` resolving makes the run's one send (the product's
    metadata); the plan's sends cannot fit what is left, so the plan is
    refused before any of it is sent, ``plan.too_large`` naming
    ``attempts``."""
    query = case_query("geometry")
    run = h.engine.start(query, settings=RunSettings(budgets=Budgets(attempts=1)))
    assert run.wait(WAIT)
    sends = run_sends(h, run)
    assert len(sends) == 1  # one send left the engine
    assert sends[0].kind == "metadata" and sends[0].endpoint == "metadata"  # and it was resolving's metadata read
    assert run.state == RunState.FAILED
    with pytest.raises(PlanLimitError) as info:
        run.result(timeout=WAIT)
    (issue,) = info.value.issues
    assert (issue.code, issue.field, issue.path, issue.value) == ("plan.too_large", "settings", ("budgets", "attempts"), "attempts")


def test_a_resend_with_no_attempt_left_ends_its_work_limit_exceeded_naming_attempts(h):
    query = case_query("geometry")
    plan = h.engine.plan(query)
    planned = plan.estimates.requests_exact
    h.inject(Fault("data", "fail", path={"state": "10"}, times=1))
    run = h.engine.start(plan, settings=RunSettings(budgets=Budgets(attempts=planned)))
    result = run.result(timeout=WAIT)
    sends = run_sends(h, run)
    assert len(sends) == planned  # every send counted, the failed one and its resend included
    assert [x.attempt for x in sends if x.work == sends[0].work] == [1, 2]
    # The resend took the attempt the last planned item needed: it ends
    # limit_exceeded, never sent, naming the limit.
    limited = [r for r in result.coverage.work if r.state == "limit_exceeded"]
    assert [r.work.id for r in limited] == [plan.work[-1].id] and limited[0].attempts == ()
    assert "budgets.attempts" in limited[0].failure.reason
    assert [n.path for n in limit_notices(result)] == [("budgets", "attempts")]
    assert "limit_exceeded" in {f["kind"] for f in result.failures} and result.data_complete
    assert all(r.state in ("answered", "empty") for r in result.coverage.work if r is not limited[0] and r.run == run.id)
    result.close()


class Events:
    def __init__(self):
        self.items = []

    def __call__(self, event):
        self.items.append(event)

    def finished(self, work_id):
        from cendat.contracts import WorkFinished

        return [e for e in self.items if isinstance(e, WorkFinished) and e.work_id == work_id]


def _limited_everywhere(run, result, events, limit):
    """The one item a limit stopped names it on its failure, on its
    ``WorkFinished`` event and on the result's failure that bears on it."""
    (limited,) = [r for r in result.coverage.work if r.state == "limit_exceeded"]
    assert limited.failure.limit == limit
    assert run.wait(WAIT)
    from cendat.contracts import RunFinished

    deadline = time.monotonic() + WAIT
    while not any(isinstance(e, RunFinished) for e in events.items) and time.monotonic() < deadline:
        time.sleep(0.01)
    (event,) = events.finished(limited.work.id)
    assert (event.state, event.limit) == ("limit_exceeded", limit)
    assert [f.limit for f in result.failures if f.work_id == limited.work.id] == [limit]
    others = [e for e in events.items if type(e).__name__ == "WorkFinished" and e.work_id != limited.work.id]
    assert all(e.limit is None for e in others)
    return limited


def test_the_attempts_limit_is_named_on_the_failure_and_on_its_event(h):
    plan = h.engine.plan(case_query("geometry"))
    h.inject(Fault("data", "fail", path={"state": "10"}, times=1))
    events = Events()
    run = h.engine.start(plan, settings=RunSettings(budgets=Budgets(attempts=plan.estimates.requests_exact)), on_event=events)
    result = run.result(timeout=WAIT)
    try:
        _limited_everywhere(run, result, events, "attempts")
    finally:
        result.close()


def test_the_partitions_limit_counts_what_the_walk_counts_and_is_named_before_any_data_is_sent(h):
    """One leaf of state 10 naming three counties counts four against
    budgets.partitions (the leaf and each of its codes): a limit of three
    refuses the query while it is resolved, naming the setting, and no data
    request is sent; four is enough, and a split of the leaf's codes never
    needs more than its codes counted."""
    query = Query(targets=(_target(ACS5_2023, COUNTY),), scope=(Clause(where={"state": "10", "county": ["001", "003", "999"]}),))
    run = h.engine.start(query, settings=RunSettings(budgets=Budgets(partitions=3)))
    with pytest.raises(PlanLimitError) as info:
        run.result(timeout=WAIT)
    assert run.state == RunState.FAILED
    assert [i.path for i in info.value.issues] == [("budgets", "partitions")]
    assert not [x for x in run_sends(h, run) if x.kind == "data"]
    h.inject(Fault("data", "withhold", path={"state": "10"}, withhold=("003",), times=1))
    enough = h.engine.start(query, settings=RunSettings(budgets=Budgets(partitions=4)))
    result = enough.result(timeout=WAIT)
    try:
        assert result.complete and not [w for w in result.coverage.work if w.state == "limit_exceeded"]
    finally:
        result.close()


def test_the_expansion_allowance_is_named_on_the_failure_and_on_its_event(h, monkeypatch):
    from cendat.engine import execute as execute_module

    query = Query(targets=(_target(ACS5_2023, COUNTY),), scope=(Clause(where={"state": "10", "county": ["001", "003", "999"]}),))
    monkeypatch.setattr(execute_module.P, "allowance", lambda work, kind=None: 0)
    events = Events()
    run = h.engine.start(query, on_event=events)
    result = run.result(timeout=WAIT)
    try:
        _limited_everywhere(run, result, events, "expansion")
    finally:
        result.close()


def test_a_saved_result_with_a_limited_failure_keeps_its_limit(h, tmp_path):
    from cendat.engine import load_result

    plan = h.engine.plan(case_query("counties_listed"))
    result = h.engine.start(plan, settings=RunSettings(budgets=Budgets(work=len(plan.work)))).result(timeout=WAIT)
    try:
        assert [f.limit for f in result.failures] == ["work"]
        assert result.failures[0].to_json()["limit"] == "work"
        result.save(tmp_path / "saved")
        loaded = load_result(tmp_path / "saved")
        try:
            assert loaded.failures == result.failures and loaded.coverage == result.coverage
            assert [f.limit for f in loaded.failures] == ["work"]
        finally:
            loaded.close()
    finally:
        result.close()


def test_a_failure_written_before_it_could_name_a_limit_still_loads():
    from pathlib import Path

    from cendat.contracts import FailureRecord
    from cendat.engine import load_result

    golden = Path(__file__).resolve().parent / "fixtures" / "archives" / "incomplete"
    loaded = load_result(golden)
    try:
        assert loaded.failures and all(f.limit is None for f in loaded.failures)
        assert all("limit" not in f.to_json() for f in loaded.failures)  # written only when set
        document = loaded.failures[0].to_json()
        assert FailureRecord.from_json(document) == loaded.failures[0]
        assert FailureRecord.from_json({**document, "limit": "rows"}).limit == "rows"
    finally:
        loaded.close()


def test_work_at_the_number_of_planned_items_adds_nothing_and_attempts_every_planned_item(h):
    query = case_query("counties_listed")  # county 999 does not exist: its batch would be split
    plan = h.engine.plan(query)
    run = h.engine.start(plan, settings=RunSettings(budgets=Budgets(work=len(plan.work))))
    result = run.result(timeout=WAIT)
    mine = [r for r in result.coverage.work if r.run == run.id]
    assert sorted(r.work.id for r in mine if r.attempts) == sorted(w.id for w in plan.work)
    (limited,) = [r for r in mine if r.state == "limit_exceeded"]
    assert not limited.attempts and limited.work.kind == "confirm" and len(mine) == len(plan.work) + 1
    assert "budgets.work" in limited.failure.reason
    assert [n.path for n in limit_notices(result)] == [("budgets", "work")]
    assert len(result.coverage.partitions) == len(plan.partitions) and not result.complete
    result.close()


@pytest.mark.parametrize("limit", ["work", "partitions", "attempts"])
def test_a_plan_the_settings_cannot_afford_is_refused_before_anything_is_sent(h, limit):
    query = case_query("batches")
    plan = h.engine.plan(query)
    # Reusing the plan still requires room for three leaves and seven named counties.
    assert len(plan.partitions) == 3 and sum(len(p.expect) for p in plan.partitions) == 7
    need = {"work": len(plan.work), "partitions": 10, "attempts": plan.estimates.requests_exact}[limit]
    run = h.engine.start(plan, settings=RunSettings(budgets=Budgets(**{limit: need - 1})))
    assert run.wait(WAIT) and run.state == RunState.FAILED
    with pytest.raises(PlanLimitError) as info:
        run.result(timeout=WAIT)
    assert [i.path for i in info.value.issues] == [("budgets", limit)]
    assert run_sends(h, run) == []
    # With exactly enough, it runs.
    again = h.engine.start(plan, settings=RunSettings(budgets=Budgets(**{limit: need})))
    assert again.result(timeout=WAIT).complete


def test_a_metadata_send_that_cannot_be_made_fails_resolving_naming_the_limit(h):
    run = h.engine.start(case_query("two_products"), settings=RunSettings(budgets=Budgets(attempts=1)))
    assert run.wait(WAIT) and run.state == RunState.FAILED
    with pytest.raises(PlanLimitError) as info:
        run.result(timeout=WAIT)
    assert [i.path for i in info.value.issues] == [("budgets", "attempts")]
    assert [x.kind for x in run_sends(h, run)] == ["metadata"]


def test_a_lookup_that_cannot_be_made_fails_resolving_naming_the_limit(h):
    run = h.engine.start(case_query("tracts"), settings=RunSettings(budgets=Budgets(attempts=1)))
    assert run.wait(WAIT) and run.state == RunState.FAILED
    with pytest.raises(PlanLimitError) as info:
        run.result(timeout=WAIT)
    assert [i.path for i in info.value.issues] == [("budgets", "attempts")]
    assert [x.kind for x in run_sends(h, run)] == ["metadata"]


def test_the_register_name_of_a_metadata_send_says_what_it_reads(h, monkeypatch):
    names = []
    real = scheduler_module.Grants.ask

    def asking(self, requester, want, wake):
        names.append(want.name)
        return real(self, requester, want, wake)

    monkeypatch.setattr(scheduler_module.Grants, "ask", asking)
    run = h.engine.start(case_query("two_products"))
    run.result(timeout=WAIT).close()
    metadata = [n for n in names if "-metadata-" in n]
    assert len(metadata) == 2 and len(set(metadata)) == 2
    assert {n.split("-metadata-")[1] for n in metadata} == {"acs-acs5-2023-1", "test-micro-2023-1"}


# --------------------------------------------------------------------------
# What a plan states
# --------------------------------------------------------------------------


def test_a_preview_states_what_it_sent_its_work_by_kind_and_a_ceiling_on_sends(h):
    query = Query(targets=(_target(ACS5_2023, COUNTY, SERIES[:60]),),
                  scope=(Clause(where={"state": "44", "county": ["001", "003"]}),), options=Options(geometry=True))
    mark = len(h.sends())
    plan = h.engine.plan(query)
    s = plan.summary()
    assert s.resolve_sends == len(h.sends()) - mark == 1
    assert s.work_by_kind == (("data", 2), ("geometry_page", 1), ("join", 1))
    assert s.requests_by_kind == (("data", 2), ("geometry_page", 1))
    assert s.requests_exact == 3
    # Two codes and eight more, each asked for again as two chunks and a join.
    assert s.requests_estimated == 3 + (2 + 8) * 3
    assert s.sends_ceiling == s.requests_estimated * 4 and plan.summary(retries=0).sends_ceiling == s.requests_estimated
    assert plan.sends_ceiling(1) == s.requests_estimated * 2


@pytest.mark.parametrize("name", CASE_NAMES)
def test_a_healthy_run_makes_the_sends_its_plan_states(h, name):
    query = case_query(name)
    mark = len(h.sends())
    plan = h.engine.plan(query)
    assert len(h.sends()) - mark == plan.resolve_sends
    run = h.engine.start(plan)
    result = run.result(timeout=WAIT)
    sends = run_sends(h, run)
    planned = {w.id for w in plan.work}
    first = [x for x in sends if x.work in planned and x.attempt == 1]
    added = [x for x in sends if x.work not in planned]
    assert len(first) == plan.estimates.requests_exact
    assert len(sends) == len(first) + len(added)  # nothing resent in a healthy run
    assert len(added) <= plan.estimates.requests_estimated - plan.estimates.requests_exact
    assert len(sends) <= plan.sends_ceiling(RunSettings().retries)
    result.close()


def test_twelve_counties_in_two_chunks_stay_within_what_the_plan_states(h):
    counties = ["001"] + [f"{k:03d}" for k in range(101, 122, 2)]  # eleven the world does not hold
    query = Query(targets=(_target(ACS5_2023, COUNTY, SERIES[:60]),),
                  scope=(Clause(where={"state": "44", "county": counties}),), options=Options(names=True, geoids=True))
    plan = h.engine.plan(query)
    run = h.engine.start(plan)
    result = run.result(timeout=WAIT)
    data = [x for x in run_sends(h, run) if x.kind == "data"]
    held = {p[1] for p in h.places(ACS5_2023, "county") if p[0] == "44"}
    missing = len(set(counties) - held)
    assert missing == 11
    # Each county the reply left out is asked for again in two chunks.
    assert plan.estimates.requests_exact == 2 and len(data) == 2 + missing * 2
    assert len(data) <= plan.estimates.requests_estimated and result.complete
    result.close()


def test_the_run_enforces_the_ceiling_its_plan_states(h, monkeypatch):
    from cendat.contracts import Plan

    plan = h.engine.plan(case_query("counties_listed"))
    # A plan whose ceiling were understated: the run stops at the ceiling
    # rather than send more than its plan says.
    monkeypatch.setattr(Plan, "sends_ceiling", lambda self, retries=3: self.estimates.requests_exact)
    run = h.engine.start(plan)
    result = run.result(timeout=WAIT)
    assert len(run_sends(h, run)) == plan.estimates.requests_exact
    (limited,) = [r for r in result.coverage.work if r.state == "limit_exceeded"]
    assert limited.attempts == () and [n.value for n in limit_notices(result)] == ["planned_sends"]
    result.close()


def test_a_join_is_not_a_reply_and_is_not_held_to_the_reply_limit(h):
    query = Query(targets=(_target(ACS5_2023, COUNTY, SERIES[:60]),),
                  scope=(Clause(where={"state": "44", "county": ["001", "003", "005", "007"]}),),
                  options=Options(names=True, geoids=True))
    first = h.engine.start(query)
    healthy = first.result(timeout=WAIT)
    largest = max(x.nbytes for x in run_sends(h, first))
    healthy.close()
    run = h.engine.start(query, settings=RunSettings(budgets=Budgets(reply_bytes=largest)))
    result = run.result(timeout=WAIT)
    assert result.complete and [r.state for r in result.coverage.work if r.work.kind == "join"] == ["answered"]
    result.close()


def test_a_longer_key_set_after_planning_divides_the_request_it_would_make_too_long(h):
    tracts = sorted(p[2] for p in h.places(LARGE_2023, "tract") if p[:2] == ("06", "001"))[:40]
    query = Query(targets=(_target(LARGE_2023, LEVELS["tract"], ("B00001_001E",)),),
                  scope=(Clause(where={"state": "06", "county": "001", "tract": tracts}),))
    first = h.engine.plan(query)
    (request,) = [w.request for w in first.work if w.kind == "data"]
    budget = encoded_length(request, key_length=32)  # the batch just fits with the key held now
    settings = RunSettings(plan=PlanPolicy(url_budget=budget))
    plan = h.engine.plan(query, settings=settings)
    assert len([w for w in plan.work if w.kind == "data"]) == 1
    h.engine.set_credential(Credential("b" * 128))
    run = h.engine.start(plan, settings=settings)
    result = run.result(timeout=WAIT)
    data = [x for x in run_sends(h, run) if x.kind == "data"]
    assert data and all(len(x.url.encode("utf-8")) + len("&key=") + 128 <= budget for x in data)
    assert result.complete and len(data) == 2 and sorted(c for x in data for c in x.codes) == tracts
    result.close()


def test_every_account_is_settled_when_its_run_ends(h, accounts):
    h.inject(Fault("data", "withhold", path={"state": "10"}, withhold=("003",), times=1))
    query = Query(targets=(_target(ACS5_2023, COUNTY),), scope=(Clause(where={"state": "10", "county": ["001", "003", "999"]}),))
    run = h.engine.start(query, settings=RunSettings(budgets=Budgets(partitions=4)))
    run.result(timeout=WAIT).close()
    refused = h.engine.start(query, settings=RunSettings(budgets=Budgets(partitions=3)))
    with pytest.raises(PlanLimitError):
        refused.result(timeout=WAIT)
    assert accounts and all(a.outstanding() == {} for a in accounts)


@pytest.mark.parametrize("limit", [None, "bytes_in_flight", "retained_bytes", "rows"])
def test_every_account_is_settled_when_its_run_ends_with_bodies_and_storage_held(h, accounts, limit):
    """The limits in bytes too: a reply's body, the chunks of a join (the
    wide case asks for its columns in chunks) and the private storage of
    rows are all given back when the run ends, whether a limit stopped it
    or not; what the published result holds stays used, until it is closed.
    Each limit is set below what a healthy run of the same query used (for
    bodies: one more byte than its largest reply, so the chunks of a join
    cannot all be held)."""
    policy = PlanPolicy(max_columns=3)
    for name in ("wide", "counties"):
        healthy = h.engine.start(case_query(name), settings=RunSettings(plan=policy))
        held = healthy.result(timeout=WAIT)
        used = [a for a in accounts if a.used("work")][-1]
        retained = used.used("retained_bytes")
        assert retained == held.retained_bytes > 0
        held.close()
        assert used.used("retained_bytes") == 0  # given back with the result's storage
        largest = max(x.nbytes for x in run_sends(h, healthy) if x.kind == "data")
        amount = {"bytes_in_flight": largest + 1, "retained_bytes": retained // 2,
                  "rows": used.used("rows") // 2}.get(limit)
        budgets = Budgets(**{limit: amount}) if limit else Budgets()
        run = h.engine.start(case_query(name), settings=RunSettings(plan=policy, budgets=budgets))
        result = run.result(timeout=WAIT)
        assert accounts and all(a.outstanding() == {} for a in accounts), [a.outstanding() for a in accounts]
        stored = [a for a in accounts if a.used("work")][-1].used("retained_bytes")
        # what the account holds is what the result holds (rows, and chunks kept for inspection)
        assert stored == result.retained_bytes and (stored > 0) == (result[0].n_rows > 0 or bool(result[0].fragments)), (
            name, stored, result[0].n_rows)
        stopped = {w.failure.limit for w in result.coverage.work if w.state == "limit_exceeded"}
        assert stopped == ({limit} if limit else set()), (name, stopped)
        result.close()
