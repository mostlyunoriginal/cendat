"""Regression tests for evidence shared across targets and retained across retries."""

import dataclasses
import json

import pytest

from cendat.contracts import ALL, Budgets, Clause, Plan, PlanLimitError, PlanPolicy, QueryFileError, RetrySelector, RunSettings, RunState
from cendat.contracts import RunStateError, Variables
from cendat.engine import load_result
from cendat.testing import ACS5_2022, Empty, Fatal, Gate, Stall, county_case

from . import scope_drive as D
from . import scope_oracles as O
from .fixtures.archives.editing import Edit
from .test_scope_walk_engine import L3, TWELVE, WAIT, FailingChecks, FailingData, Trees, _engine, _rows, _sends

ONCE = RunSettings(retries=0)
GEOMETRY = RetrySelector(what="geometry")


def places(result):
    return {"".join(p) for p in D.result_places(result, L3)}


def tree(*addresses):
    return O.Tree(L3, [tuple(p) for p in addresses])


def same_product(clauses):
    case = Trees([tree("111", "121")] * 2, clauses)
    first, second = case.query.targets
    case.query = dataclasses.replace(case.query, targets=(first, dataclasses.replace(second, product=first.product,
                                     measures=Variables(names=("B00002_001E",)))))
    case.columns = (case.columns[0], (dataclasses.replace(case.columns[1][0], name="B00002_001E"),) + case.columns[1][1:])
    return case


def test_one_listing_for_two_measures_of_one_product(tmp_path):
    case = same_product([{"state": "1"}])
    with _engine(case) as engine:
        result = engine.start(case.query).result(timeout=WAIT)
        assert result.complete and [s.n_rows for s in result.sets] == [2, 2]
        assert len(_sends(engine, result.run_id, "lookup")) == 1
        a, b = result.coverage.discoveries
        assert a.work == b.work and a.work and a.target != b.target
        result.save(tmp_path / "r")
        with load_result(tmp_path / "r") as loaded:
            assert loaded.coverage == result.coverage


@pytest.mark.parametrize("shared", [True, False])
def test_a_row_of_another_measure_proves_the_listing_short(shared, tmp_path):
    case = same_product([{"state": "1"}, {"state": "1", "county": "2", "tract": "1"}])
    if not shared:
        other = dataclasses.replace(case.query.targets[1], product=ACS5_2022)
        case.query = dataclasses.replace(case.query, targets=(case.query.targets[0], other))
    # The first measure's wildcard omits 121. Fail its precise check so that
    # only the other measure supplies the missing child's row.
    case.parts[0] = FailingChecks(case.parts[0].tree, case.parts[0].oracle_clauses)
    case.arm(0, D.Faults(listings={("county", ("1",)): ("2",)}, drop={tuple("121")}))
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        assert [s.n_rows for s in first.sets] == [1, 2]
        assert [d.outcome for d in first.coverage.discoveries] == (["conflict"] * 2 if shared else ["found"] * 2)
        assert not first.complete
        first.save(tmp_path / "one")
        case.disarm()
        with load_result(tmp_path / "one") as loaded:
            after = engine.retry(loaded).result(timeout=WAIT)
            assert after.complete and [s.n_rows for s in after.sets] == [2, 2]


class GatedChecks(FailingChecks):
    gate = None

    def next_outcome(self, kind, *args, **kwargs):
        if kind == "lookup" and self.gate is not None:
            return Stall(self.gate)
        return super().next_outcome(kind, *args, **kwargs)


@pytest.mark.parametrize("mode", ["selected", "geometry", "cancel"])
def test_unreplaced_leaf_keeps_every_successful_segment(mode, tmp_path):
    case = GatedChecks(tree("111", "112", "121", "122", "131"), [{"state": "1"}, {"state": "1", "tract": "1"}])
    case.faults = D.Faults(drop={tuple("111"), tuple("121")})
    case.armed = True
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        assert places(first) == {"112", "122", "131"}
        case.armed = False
        if mode == "cancel":
            case.gate = Gate()
        which = {"geometry": GEOMETRY, "selected": RetrySelector(partitions=("p000001",))}.get(mode, RetrySelector())
        run = engine.retry(first, which=which)
        if case.gate:
            assert case.gate.wait_entered(5)
            run.cancel()
            case.gate = None
        second = run.result(timeout=WAIT)
        assert places(second) == places(first) | ({"111"} if mode == "selected" else set())
        assert run.state == (RunState.CANCELLED if mode == "cancel" else RunState.INCOMPLETE)
        assert not any(f.kind == "exception" for f in second.failures)
        second.save(tmp_path / "again")
        with load_result(tmp_path / "again") as loaded:
            healthy = engine.retry(loaded).result(timeout=WAIT)
        assert healthy.complete and places(healthy) == {"111", "112", "121", "122", "131"}


@pytest.mark.parametrize("failure", ["11", "12"])
def test_a_listing_stays_contradicted_even_if_only_the_old_listing_saw_the_child(failure, tmp_path):
    case = FailingData(tree("111", "121"), [{"state": "1"}])
    case.armed, case.failing = True, {tuple(failure)}
    with _engine(case) as engine:
        result = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        origin = result.run_id
        case.failing = set()
        case.faults = D.Faults(listings={("county", ("1",)): ("2",)})
        for i in range(3):
            retry = engine.retry(result)
            result.close()
            result = retry.result(timeout=WAIT)
            assert not result.complete and places(result) == {"111"}
            (missing,) = result.coverage.owed_discoveries()
            assert missing.outcome == "conflict" and missing.evidence[0][:2] == ("2", origin)
            assert all(("county", "2") not in s.path for s in _sends(engine, retry.id))
            result.save(tmp_path / str(i))
            result.close()
            result = load_result(tmp_path / str(i))
        case.armed = False
        with result:
            healthy = engine.retry(result).result(timeout=WAIT)
        assert healthy.complete and places(healthy) == {"111", "121"}


@pytest.mark.parametrize("answer", [("1",), "fail"])
def test_evidence_survives_a_skipped_prefix(answer, tmp_path):
    case = FailingData(tree("111", "121", "211"), [{}])
    case.armed, case.failing = True, {("2", "1")}
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.failing = set()
        case.faults = D.Faults(listings={("state", ()): answer})
        second = engine.retry(first).result(timeout=WAIT)
        assert places(second) == ({"211"} if answer != "fail" else {"111", "121"}) and not second.complete
        second.save(tmp_path / "absent")
        case.faults = D.Faults(listings={("county", ("1",)): ("2",)})
        with load_result(tmp_path / "absent") as loaded:
            third = engine.retry(loaded).result(timeout=WAIT)
        assert not third.complete and places(third) == {"111", "211"}
        (missing,) = third.coverage.owed_discoveries()
        assert missing.prefix == ("1",) and missing.outcome == "conflict" and missing.evidence[0][0] == "2"
        case.armed = False
        healthy = engine.retry(third).result(timeout=WAIT)
        assert healthy.complete and places(healthy) == {"111", "121", "211"}


def geometry_case(states=("10", "44")):
    case = county_case({s: ["001", "003"] if s == "10" else ["001"] for s in states},
                       geometry=True, without_features=("0500000US44001",))
    case.levels = ((),)
    case.query = dataclasses.replace(case.query, scope=(Clause(where=()),))
    return case


def change_state(edit):
    # Keep all the saved pieces consistent, including the packed geography cell.
    def replace(s):
        return s.replace('"44"', '"99"').replace("US44001", "US99001").replace("'44'", "'99'")

    changed = json.loads(replace(json.dumps(edit.ledger)))
    edit.ledger.update(changed)
    columns = edit.layout()["segments"][0]["columns"]
    columns[4]["data"][2] = 99
    for old, new in ((b"US44001", b"US99001"), (b"State 44", b"State 99")):
        for column in columns:
            if column["kind"] == "text":
                column["blob"] = bytes.fromhex(column["blob"]).replace(old, new).hex()
            elif column["kind"] == "dict":
                column["values"] = [v and v.replace(old.decode(), new.decode()) for v in column["values"]]


@pytest.mark.parametrize("which", [GEOMETRY, RetrySelector()])
def test_retry_never_sends_an_invented_boundary_address(which, tmp_path):
    case = geometry_case()
    folder = tmp_path / "edited"
    with _engine(case) as engine:
        with engine.start(case.query).result(timeout=WAIT) as first:
            assert first.data_complete and not first.complete
            first.save(folder)
        with Edit(folder) as edit:
            change_state(edit)
        with load_result(folder) as loaded:
            assert _rows(loaded)[-1][-2] == "99"
            result = engine.retry(loaded, which=which).result(timeout=WAIT)
        sent = _sends(engine, result.run_id)
        assert all("99" not in str((s.path, s.codes)) for s in sent)
        assert [s.kind for s in sent].count("lookup") == 1
        assert all("99" not in str(w.work.request.tiger.filters) for w in result.coverage.work
                   if w.run == result.run_id and w.work.kind == "geometry_page")
        assert all(row[-2] != "99" for row in _rows(result))
        assert result.coverage.discoveries[0].outcome == "conflict" and not result.complete


def test_boundary_retry_with_new_and_vanished_roots_never_fetches_data():
    case = geometry_case()
    with _engine(case) as engine:
        first = engine.start(case.query).result(timeout=WAIT)
    with _engine(geometry_case(("44", "48"))) as engine:
        result = engine.retry(first, which=GEOMETRY).result(timeout=WAIT)
        sent = _sends(engine, result.run_id)
        assert [s.kind for s in sent] == ["lookup", "geometry_page"]
        assert sent[1].path == (("state", "44"),)
        assert [(pc.partition.path[0][1], pc.data) for pc in result.coverage.partitions] == [
            ("44", "answered"), ("48", "unresolved")]
        assert result.coverage.partitions[-1].reason == "not_attempted"
        assert [d.outcome for d in result.coverage.discoveries] == ["conflict"]
        assert [row[-2] for row in _rows(result)] == ["44"]


@pytest.mark.parametrize("resolver", [False, True])
def test_a_finished_plan_cannot_be_erased_to_bypass_admission(resolver, tmp_path):
    case = geometry_case()
    with _engine(case) as engine:
        with engine.start(case.query).result(timeout=WAIT) as first:
            first.save(tmp_path / "a")
    with Edit(tmp_path / "a") as edit:
        edit.manifest["plan_digest"] = None
        if resolver:
            edit.manifest["resolution"]["resolver"] = 22
    with pytest.raises(QueryFileError) as caught:
        load_result(tmp_path / "a")
    assert caught.value.codes == ("file.damaged",)


def test_retry_does_not_inherit_a_foreign_policy_version(tmp_path):
    case = geometry_case()
    with _engine(case) as engine:
        with engine.start(case.query).result(timeout=WAIT) as first:
            first.save(tmp_path / "a")
        with Edit(tmp_path / "a") as edit:
            edit.manifest["policy_version"] = 22
        with load_result(tmp_path / "a") as parent, pytest.raises(RunStateError) as caught:
            engine.retry(parent).result(timeout=WAIT)
        assert caught.value.codes == ("retry.incompatible",)


class Wide(D.TreeCase):
    empty_last = False

    def next_outcome(self, kind, target, path=(), codes=None, chunk=None, request=None):
        if self.armed and kind in ("data", "confirm") and (not self.levels[0] or request.for_[1] is not ALL):
            if self.empty_last and dict(request.in_)["county"] == ("2",):
                return Empty()
            if "B00003_001E" in request.get:
                return Fatal()
        return super().next_outcome(kind, target, path, codes, chunk, request)


WIDE = RunSettings(retries=0, plan=PlanPolicy(max_columns=2))


@pytest.mark.parametrize("empty", [False, True])
def test_each_failed_check_keeps_its_own_chunks(empty, tmp_path):
    case = Wide(tree("111", "112", "121"), [{"state": "1"}, {"state": "1", "tract": "1"}], wildcards=("county",), measures=3)
    case.armed, case.empty_last = True, empty
    case.faults = D.Faults(drop={tuple("111"), tuple("121")})
    with _engine(case) as engine:
        first = engine.start(case.query, settings=WIDE).result(timeout=WAIT)
        assert not first.complete and places(first) == {"112"}
        expected = {"1"} if empty else {"1", "2"}
        assert {f.page(0, 1).rows[0][-2] for f in first[0].fragments} == expected
        first.save(tmp_path / "f")
        with load_result(tmp_path / "f") as loaded:
            second = engine.retry(loaded, which=GEOMETRY).result(timeout=WAIT)
        assert {f.page(0, 1).rows[0][-2] for f in second[0].fragments} == expected
        case.armed = False
        third = engine.retry(second).result(timeout=WAIT)
        assert third.complete and not third[0].fragments


def test_a_kept_chunk_contradicts_a_listing(tmp_path):
    case = Wide(tree("111", "121"), [{"state": "1"}, {"state": "1", "county": "2", "tract": "1"}], measures=3)
    case.armed = True
    case.faults = D.Faults(listings={("county", ("1",)): ("2",)})
    with _engine(case) as engine:
        first = engine.start(case.query, settings=WIDE).result(timeout=WAIT)
        assert {f.page(0, 1).rows[0][-2] for f in first[0].fragments} == {"1", "2"}
        assert first.coverage.discoveries[0].outcome == "conflict"
        first.save(tmp_path / "chunk")
        with load_result(tmp_path / "chunk") as loaded:
            assert loaded.coverage.discoveries == first.coverage.discoveries


@pytest.mark.parametrize("reuse", ["plan", "retry"])
def test_a_smaller_budget_counts_the_whole_walk_even_if_reused(reuse):
    case = D.TreeCase(tree("111"), [{"state": "1"}, {"tract": "1"}])
    with _engine(case) as engine:
        plan = engine.plan(case.query)
        first = engine.start(plan).result(timeout=WAIT)
        assert first.complete
        settings = RunSettings(budgets=Budgets(partitions=1))
        with pytest.raises(PlanLimitError) as caught:
            (engine.start(plan, settings=settings) if reuse == "plan" else engine.retry(first, settings=settings)).result(timeout=WAIT)
        assert caught.value.issues[0].path == ("budgets", "partitions")


def test_an_unaffordable_expansion_records_one_refusal(tmp_path):
    codes = [str(i) for i in range(100)]
    case = D.TreeCase(tree("111"), [{}, {"state": "1", "county": codes, "tract": "9"}], wildcards=("state", "county"))
    with _engine(case) as engine:
        result = engine.start(case.query, settings=RunSettings(budgets=Budgets(work=1))).result(timeout=WAIT)
        assert places(result) == {"111"} and not result.complete
        assert len(result.coverage.work) <= 2
        assert [f.limit for f in result.failures] == ["work"]
        result.save(tmp_path / "limited")
        with load_result(tmp_path / "limited") as loaded:
            assert engine.retry(loaded).result(timeout=WAIT).complete


@pytest.mark.parametrize("limit", [256, 4000])
def test_checks_batch_the_columns_actually_sent(limit):
    codes = [f"{i:06d}" for i in range(10)]
    case = D.TreeCase(O.Tree(L3, [("44", "001", "000100"), ("44", "001", "000200")]),
                      [{"state": "44"}, {"state": "44", "county": "001", "tract": codes}], wildcards=("county",), measures=10)
    settings = RunSettings(plan=PlanPolicy(max_columns=2, url_budget=limit), budgets=Budgets(attempts=11), retries=0)
    with _engine(case) as engine:
        result = engine.start(case.query, settings=settings).result(timeout=WAIT)
        assert result.complete and result[0].n_rows == 2
        assert len([s for s in case.trace if s.kind in ("data", "confirm")]) == 10


def test_an_explicit_product_and_its_leaves_must_fit_before_any_listing():
    case = D.TreeCase(tree("111"), [{"state": "1", "county": list("1234"), "tract": ["1", "2"]}, {"state": "1"}])
    with _engine(case) as engine:
        with pytest.raises(PlanLimitError):
            engine.plan(case.query, settings=RunSettings(budgets=Budgets(partitions=8)))
        assert case.trace == []


def test_explicit_places_of_both_targets_must_fit_before_the_first_listing():
    case = same_product([{"state": "1", "county": list("1234"), "tract": ["1", "2"]}, {"state": "1"}])
    with _engine(case) as engine:
        with pytest.raises(PlanLimitError):
            engine.plan(case.query, settings=RunSettings(budgets=Budgets(partitions=17)))
        assert all(not part.trace for part in case.parts)


@pytest.mark.parametrize("present", [True, False])
def test_twelve_named_codes_with_partial_or_empty_confirmation(present):
    places = [("44", "001", "000100")] + ([("44", "009", t) for t in TWELVE[:3]] if present else [])
    case = D.TreeCase(O.Tree(L3, places), [{"state": "44"}, {"state": "44", "county": "009", "tract": list(TWELVE)},
                                            {"state": "44", "tract": TWELVE[0]}], wildcards=("county",))
    case.faults, case.armed = D.Faults(drop=set(places[1:])), True
    with _engine(case) as engine:
        result = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        assert result.complete and set(D.result_places(result, L3)) == set(places)
        checks = [s.codes for s in case.trace if s.kind == "confirm" and dict(s.within)["county"] == ("009",)]
        assert checks == [TWELVE] + ([(t,) for t in TWELVE[3:]] if present else [])


@pytest.mark.parametrize("field,value", [("level", "bogus"), ("parents", ["state", "extra"])])
def test_a_discovery_must_name_its_actual_hierarchy(field, value, tmp_path):
    case = geometry_case()
    with _engine(case) as engine:
        with engine.start(case.query).result(timeout=WAIT) as first:
            first.save(tmp_path / "edited")
    with Edit(tmp_path / "edited") as edit:
        edit.ledger["discoveries"][0][field] = value
    with pytest.raises(QueryFileError):
        load_result(tmp_path / "edited")


def test_microdata_allows_repeated_observations_but_not_two_producers():
    from cendat.engine import ledger as L

    from .test_ledger import _seg, check_record, fitted, part, record

    p = part("p000001", expect=(("10", "003"), ("10", "005")))
    (primary,) = fitted([record("w000001", [p.id], "answered")], [p])
    batch = check_record("w000002", ("003", "005"), "answered")
    single = check_record("w000003", ("003",), "answered", parent="w000002")
    records = {r.work.id: r for r in [primary, batch, single]}
    decision = L.decide_leaves([p], records.values())[p.id]
    by_work = {wid: [_seg(p.id, wid, [("1", "g" + a, "10", a) for a in codes])]
               for wid, codes in zip(records, [["001"], ["003", "005"], ["003"]])}
    assert L._leaf_rows_problem(p, decision, by_work, records, [2, 3], 2, unique=False, complete=True)


def test_plan_rejects_the_development_schema_before_reading_fields():
    case = geometry_case()
    with _engine(case) as engine:
        document = engine.plan(case.query).to_json()
    document["schema"] = 1
    with pytest.raises(QueryFileError, match="development"):
        Plan.from_json(document)


def test_an_empty_check_must_not_repeat_a_place_the_primary_already_showed():
    from .test_ledger import _messages, _seg, _stored, check_record, part, record

    p = part("p000001", expect=(("10", "003"),))
    result = _stored([p], [record("w000001", [p.id], "answered"), check_record("w000002", ("003",), "empty")],
                     [_seg(p.id, "w000001", [("1", "g3", "10", "003")])])
    assert "which its reply already showed" in _messages(result)


@pytest.mark.parametrize("document", ["coverage", "walk"])
def test_unversioned_geography_documents_get_a_development_message(document):
    from cendat.contracts import Coverage, ScopeWalk

    from contracts.walk_support import run_walk

    if document == "coverage":
        case = geometry_case()
        with _engine(case) as engine:
            with engine.start(case.query).result(timeout=WAIT) as result:
                doc = result.coverage.to_json()
        reader = Coverage
    else:
        doc = run_walk(tree("111"), [{}])[0].to_json()
        reader = ScopeWalk
    doc.pop("schema", None)
    with pytest.raises(QueryFileError, match="development"):
        reader.from_json(doc)


def test_a_carried_conflict_survives_replacing_only_the_other_targets_rows(tmp_path):
    clauses = [{"state": "1"}, {"state": "1", "county": "2"}, {"state": "1", "tract": "1"}]
    case = same_product(clauses)
    short = {("county", ("1",)): ("2",)}
    for i in range(2):
        case.parts[i] = FailingChecks(tree("111", "121", "122"), clauses)
        case.arm(i, D.Faults(listings=short, drop={tuple("121"), tuple("122")} if i == 0 else {tuple("121")}))
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        assert [s.n_rows for s in first.sets] == [1, 2]
        assert [d.outcome for d in first.coverage.discoveries] == ["conflict", "conflict"]
        leaf = next(p.id for p in first.coverage.partitions if p.partition.target == 1 and p.data == "unresolved")
        case.arm(1, D.Faults(listings=short, drop={tuple("121"), tuple("122")}))
        second = engine.retry(first, which=RetrySelector(partitions=(leaf,)), settings=ONCE).result(timeout=WAIT)
        assert [s.n_rows for s in second.sets] == [1, 2]
        assert all(d.outcome == "conflict" and d.evidence for d in second.coverage.discoveries)
        second.save(tmp_path / "second")
        with load_result(tmp_path / "second") as loaded:
            case.disarm()
            assert engine.retry(loaded).result(timeout=WAIT).complete


@pytest.mark.parametrize("reuse", ["plan", "retry"])
def test_one_leaf_and_its_one_listing_need_two_places_in_the_budget(reuse):
    case = D.TreeCase(tree("111"), [{"state": "1"}])
    with _engine(case) as engine:
        plan = engine.plan(case.query)
        first = engine.start(plan).result(timeout=WAIT)
        assert first.complete and len(first.coverage.partitions) == len(first.coverage.discoveries) == 1
        settings = RunSettings(budgets=Budgets(partitions=1))
        with pytest.raises(PlanLimitError):
            (engine.start(plan, settings=settings) if reuse == "plan" else engine.retry(first, settings=settings)).result(timeout=WAIT)
