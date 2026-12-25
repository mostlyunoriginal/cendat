"""Positive replies across targets and across a lineage of saved retries."""

import dataclasses

import pytest

from cendat.contracts import Clause, QueryFileError, RunSettings, RunState, Variables
from cendat.engine import load_result
from cendat.testing import Fatal, Gate, Stall

from . import scope_drive as D
from . import scope_oracles as O
from .fixtures.archives.editing import Edit
from .test_scope_walk_engine import L3, WAIT, FailingChecks, FailingData, Trees, _engine, _sends
from .test_shared_discovery import GEOMETRY, ONCE, WIDE, Wide, geometry_case, places, same_product, tree


def again(engine, parent, path, **kw):
    parent.save(path)
    with load_result(path) as loaded:
        return engine.retry(loaded, **kw).result(timeout=WAIT)


class Held(FailingChecks):
    gate = None
    hold = None

    def next_outcome(self, kind, target, path=(), codes=None, chunk=None, request=None):
        if self.gate and self.hold == (kind, "".join(v for _, v in path)):
            return Stall(self.gate)
        return super().next_outcome(kind, target, path, codes, chunk, request)


def cancelled(case, run):
    assert case.gate.wait_entered(5)
    run.cancel()
    result = run.result(timeout=WAIT)
    case.gate = None
    assert run.state == RunState.CANCELLED
    return result


def test_proof_below_a_prefix_never_listed(tmp_path):
    case = FailingChecks(tree("111", "121", "211"), [{}, {"tract": "1"}], wildcards=("state", "county"))
    case.armed = True
    short = {("state", ()): ("1",)}
    case.faults = D.Faults(listings=short, drop={tuple("211")})
    with _engine(case) as engine:
        a = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.faults = D.Faults(listings=short, drop={tuple("111"), tuple("121")})
        b = again(engine, a, tmp_path / "a")
        case.faults = D.Faults(listings={("county", ("1",)): ("2",)}, drop={tuple("121")})
        c = again(engine, b, tmp_path / "b")
        assert not c.complete and any(d.prefix == ("1",) and d.outcome == "conflict" for d in c.coverage.discoveries)
        case.armed = False
        d = again(engine, c, tmp_path / "c")
        assert d.complete and places(d) == {"111", "121", "211"}


@pytest.mark.parametrize("initial", [False, True])
def test_lookup_before_cancel_still_proves_both_states(initial, tmp_path):
    case = Held(tree("111", "211"), [{}])
    with _engine(case) as engine:
        if not initial:
            case.armed, case.faults = True, D.Faults(sequence=("fail",))
            a = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.gate, case.hold = Gate(), ("lookup", "1")
        run = engine.start(case.query) if initial else engine.retry(a)
        b = cancelled(case, run)
        assert any(w.found == ("1", "2") for w in b.coverage.work)
        case.armed, case.faults = True, D.Faults(sequence=(("2",),))
        c = again(engine, b, tmp_path / "b")
        assert not c.complete and c.coverage.discoveries[0].outcome == "conflict"
        assert c.coverage.discoveries[0].evidence[0][:2] == ("2", b.run_id)
        case.armed = False
        d = again(engine, c, tmp_path / "c")
        assert d.complete and places(d) == {"111", "211"}


def levels():
    case = Trees([O.Tree(L3[:2], [tuple("11"), tuple("12")]), tree("111", "121")], [{"state": "1"}])
    a, b = case.query.targets
    case.query = dataclasses.replace(case.query, targets=(a, dataclasses.replace(b, product=a.product,
                                     measures=Variables(names=("B00002_001E",)))))
    case.columns = (case.columns[0], (dataclasses.replace(case.columns[1][0], name="B00002_001E"),) + case.columns[1][1:])
    return case


@pytest.mark.parametrize("upward", [False, True])
def test_one_measure_short_is_owed_at_its_own_level(upward, tmp_path):
    case = levels() if upward else same_product([{"state": "1"}])
    case.arm(0, D.Faults(drop={tuple("12" if upward else "121")}))
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        assert [s.n_rows for s in first.sets] == [1, 2]
        assert not first.complete and not first.data_complete and first.failures
        assert {p.partition.target for p in first.coverage.unresolved()} == {0}
        case.disarm()
        healthy = again(engine, first, tmp_path / "f")
        assert healthy.complete and [s.n_rows for s in healthy.sets] == [2, 2]
        assert {s.target for s in _sends(engine, healthy.run_id, "data")} == {0}


def test_only_clauses_of_the_receiving_level_count():
    case = levels()
    case.query = dataclasses.replace(case.query, scope=tuple(
        Clause(where=(("state", "1"), ("county", code)), levels=(target.level,))
        for code, target in zip("12", case.query.targets)))
    with _engine(case) as engine:
        first = engine.start(case.query).result(timeout=WAIT)
        assert first.complete and [s.n_rows for s in first.sets] == [1, 1]


def test_state_without_counties_owes_no_measure():
    case = D.TreeCase(O.Tree(L3, [tuple("211")], extra=[("1",)]), [{}])
    with _engine(case) as engine:
        first = engine.start(case.query).result(timeout=WAIT)
        assert first.complete and places(first) == {"211"}
        assert any(d.prefix == ("1",) and d.outcome == "empty" for d in first.coverage.discoveries)


def test_row_reveals_missed_expectation_under_covering_leaf():
    case = D.TreeCase(tree("111", "121", "122"), [{"state": "1"}, {"state": "1", "tract": "1"}], wildcards=("county",))
    case.armed = True
    case.faults = D.Faults(listings={("county", ("1",)): ("2",)}, drop={tuple("121")})
    with _engine(case) as engine:
        first = engine.start(case.query).result(timeout=WAIT)
        assert not first.complete and places(first) == {"111", "122"}
        assert first.coverage.discoveries[0].serves == "expectations"
        case.armed = False
        healthy = engine.retry(first).result(timeout=WAIT)
        assert healthy.complete and places(healthy) == {"111", "121", "122"}


def test_contradicted_replacement_keeps_previous_rows(tmp_path):
    case = FailingChecks(tree("111", "112"), [{"state": "1"}, {"state": "1", "tract": "1"}])
    case.armed, case.faults = True, D.Faults(drop={tuple("111")})
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.faults = D.Faults(drop={tuple("112")})
        second = again(engine, first, tmp_path / "a")
        assert not second.complete and places(second) == {"112"} and second.failures
        case.armed = False
        healthy = again(engine, second, tmp_path / "b")
        assert healthy.complete and places(healthy) == {"111", "112"}


@pytest.mark.parametrize("point", [("lookup", "1"), ("data", "11"), ("data", "12"), ("confirm", "11")])
def test_cancel_keeps_unsuperseded_rows(point, tmp_path):
    case = Held(tree("111", "112", "121", "122", "131"), [{"state": "1"}, {"state": "1", "tract": "1"}])
    case.armed, case.faults = True, D.Faults(drop={tuple("111"), tuple("121")})
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.armed = point[0] == "confirm"
        case.gate, case.hold = Gate(), point
        # One request at a time: nothing after the held one has been asked for.
        result = cancelled(case, engine.retry(first, settings=RunSettings(max_workers=1)))
        assert places(result) == {"112", "122", "131"} | ({"111"} if point == ("data", "12") else set())
        case.armed = False
        healthy = again(engine, result, tmp_path / "c")
        assert healthy.complete and len(places(healthy)) == 5


class HeldChunk(Wide):
    gate = None

    def next_outcome(self, kind, target, path=(), codes=None, chunk=None, request=None):
        if self.gate and kind == "data" and chunk == 2:
            return Stall(self.gate)
        return super().next_outcome(kind, target, path, codes, chunk, request)


def test_cancel_keeps_unsuperseded_fragments(tmp_path):
    case = HeldChunk(tree("111", "121"), [{"state": "1"}], measures=3)
    case.armed = True
    with _engine(case) as engine:
        first = engine.start(case.query, settings=WIDE).result(timeout=WAIT)
        old = {f.id for f in first[0].fragments}
        case.armed, case.gate = False, Gate()
        result = cancelled(case, engine.retry(first))
        assert len(old) == 2 and old <= {f.id for f in result[0].fragments}
        healthy = again(engine, result, tmp_path / "c")
        assert healthy.complete and not healthy[0].fragments


def test_failed_boundary_listing_keeps_earlier_rows_and_features(tmp_path):
    with _engine(case := geometry_case()) as engine:
        first = engine.start(case.query).result(timeout=WAIT)
        case.on("lookup", Fatal())
        result = engine.retry(first, which=GEOMETRY, settings=ONCE).result(timeout=WAIT)
        assert places_of_county(result) == places_of_county(first)
        assert result[0].geometry.n_features == first[0].geometry.n_features == 2
        after = again(engine, result, tmp_path / "b", which=GEOMETRY)
        assert places_of_county(after) == places_of_county(first)
        assert [s.kind for s in _sends(engine, after.run_id)] == ["lookup", "geometry_page"]


def places_of_county(result):
    return set(D.result_places(result, L3[:2]))


def test_lookup_still_on_record_contradicts_edited_discovery(tmp_path):
    case = FailingData(tree("111", "121"), [{"state": "1"}])
    case.armed, case.failing = True, {tuple("12")}
    with _engine(case) as engine:
        a = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        b = engine.retry(a, which=GEOMETRY).result(timeout=WAIT)
        case.failing, case.faults = set(), D.Faults(sequence=(("2",),))
        c = again(engine, b, tmp_path / "b")
        c.save(tmp_path / "c")
        with Edit(tmp_path / "c") as edit:
            d = edit.ledger["discoveries"][0]
            d.pop("evidence", None)
            d.update(outcome="found", reason=None)
            edit.ledger["failures"] = []
            edit.manifest["sets"][0]["state"] = "data"
            edit.manifest["complete"] = True
        with pytest.raises(QueryFileError):
            load_result(tmp_path / "c")
        assert c.coverage.discoveries[0].evidence[0][:2] == ("2", a.run_id)


def test_fragment_must_fit_its_own_request(tmp_path):
    case = Wide(tree("111", "112", "121"), [{"state": "1"}, {"state": "1", "tract": "1"}],
                wildcards=("county",), measures=3)
    case.armed, case.faults = True, D.Faults(drop={tuple("111"), tuple("121")})
    with _engine(case) as engine:
        with engine.start(case.query, settings=WIDE).result(timeout=WAIT) as first:
            first.save(tmp_path / "f")
    with Edit(tmp_path / "f") as edit:
        column = edit.layout()["fragments"][1]["segment"]["columns"][3]
        assert column["blob"][:2] != "31"
        column["blob"] = "31" + column["blob"][2:]  # its first character becomes "1"
    with pytest.raises(QueryFileError):
        load_result(tmp_path / "f")


def test_retired_wildcard_is_charged_with_its_original_work(tmp_path):
    from cendat.contracts import Budgets, Coverage, PlanLimitError

    addresses = [("1", "1", f"{n:04}") for n in range(1050)]
    case = FailingData(O.Tree(L3, addresses + [tuple("121")]), [{"state": "1"}])
    case.armed, case.failing = True, {tuple("12")}
    with _engine(case) as engine:
        a = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.failing = set()
        case.faults = D.Faults(listings={("county", ("1",)): ("1",)})
        b = engine.retry(a).result(timeout=WAIT)
        assert not b.complete and places(b) == {"121"}
        assert any(n.code == "retry.rows_omitted" and "1,050" in n.message and "county=1" in n.message for n in b.notices)
        blocks = b.coverage.witnesses
        assert len(blocks) == 2 and [p for w in blocks for p in w.addresses] == addresses
        assert {w.source.run for w in blocks} == {a.run_id}
        assert {w.source.work.id for w in blocks} == {a[0].pieces[0].work}
        assert b.retained_bytes > sum(w.nbytes for w in blocks) > a.retained_bytes
        assert Coverage.from_json(b.coverage.to_json()) == b.coverage
        with pytest.raises(PlanLimitError) as exc:
            engine.retry(a, settings=RunSettings(budgets=Budgets(retained_bytes=b.retained_bytes - 1))).result(timeout=WAIT)
        assert exc.value.issues[0].path == ("budgets", "retained_bytes")
        assert a[0].n_rows == len(addresses)
        b.save(tmp_path / "lost")
        with load_result(tmp_path / "lost") as loaded:
            case.faults = D.Faults(drop={addresses[-1]})
            c = engine.retry(loaded).result(timeout=WAIT)
            assert not c.complete and c.coverage.witnesses[0].addresses == (addresses[-1],)
            assert c.coverage.witnesses[0].source == blocks[0].source
            case.armed = False
            d = again(engine, c, tmp_path / "short")
            assert d.complete and d[0].n_rows == 1051 and not d.coverage.witnesses
        with Edit(tmp_path / "lost") as edit:
            edit.ledger["witnesses"][0]["addresses"][0][1] = "9"
        with pytest.raises(QueryFileError):
            load_result(tmp_path / "lost")


def test_unaffordable_comparison_refuses_and_preserves_parent():
    from cendat.contracts import Budgets, PlanLimitError

    case = FailingData(tree("111", "121"), [{"state": "1"}])
    case.armed, case.failing = True, {tuple("12")}
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.faults = D.Faults(listings={("county", ("1",)): "empty"})
        with pytest.raises(PlanLimitError) as exc:
            engine.retry(first, settings=RunSettings(budgets=Budgets(bytes_in_flight=100))).result(timeout=WAIT)
        assert exc.value.issues[0].path == ("budgets", "bytes_in_flight")
        assert places(first) == {"111"}
        case.armed = False
        assert engine.retry(first).result(timeout=WAIT).complete


def test_edited_lookup_count_cannot_erase_a_positive(tmp_path):
    case = FailingData(tree("111", "121"), [{"state": "1"}])
    case.armed, case.failing = True, {tuple("12")}
    with _engine(case) as engine:
        a = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.failing, case.faults = set(), D.Faults(sequence=(("2",),))
        b = engine.retry(a).result(timeout=WAIT)
        b.save(tmp_path / "f")
    with Edit(tmp_path / "f") as edit:
        d = edit.ledger["discoveries"][0]
        d.pop("evidence", None)
        d.update(outcome="found", reason=None)
        edit.ledger["work"][0].pop("found")
        edit.ledger["failures"] = []
        edit.manifest["sets"][0]["state"] = "data"
        edit.manifest["complete"] = True
    with pytest.raises(QueryFileError):
        load_result(tmp_path / "f")


def test_failed_send_keeps_the_last_producer_across_several_retries(tmp_path):
    case = Held(tree("111", "112"), [{"state": "1"}, {"state": "1", "tract": "1"}])
    case.armed, case.faults = True, D.Faults(drop={tuple("111")})
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
    bad = FailingData(case.tree, case.oracle_clauses)
    bad.armed, bad.failing = True, {tuple("11")}
    with _engine(bad) as engine:
        parent = first
        for n in range(3):
            parent = again(engine, parent, tmp_path / str(n), settings=ONCE)
            assert not parent.complete and places(parent) == {"112"}
            assert parent[0].pieces[0].work == first[0].pieces[0].work
        bad.armed = False
        healthy = again(engine, parent, tmp_path / "last")
        assert healthy.complete and places(healthy) == {"111", "112"}


def test_replacing_a_partial_named_batch_cannot_drop_an_earlier_row(tmp_path):
    from cendat.contracts import Budgets

    scope = [{"state": "1", "county": "1", "tract": list("1235")}]
    case = D.TreeCase(tree("111", "112"), scope)
    with _engine(case) as engine:
        a = engine.start(case.query, settings=RunSettings(budgets=Budgets(work=1))).result(timeout=WAIT)
        assert places(a) == {"111", "112"} and not a.complete
    with _engine(D.TreeCase(tree("112"), scope)) as engine:
        b = again(engine, a, tmp_path / "a")
        assert places(b) == places(a) and not b.complete
        assert any(f.kind == "code_unconfirmed" for f in b.failures)
    with _engine(case) as engine:
        c = again(engine, b, tmp_path / "b")
        assert c.complete and places(c) == places(a)


@pytest.mark.parametrize("short", [True, False])
def test_one_evidence_read_of_each_replacement_piece(short, monkeypatch):
    from collections import Counter

    from cendat.engine import ledger

    case = FailingChecks(tree("111", "112"), [{"state": "1"}, {"state": "1", "tract": "1"}])
    case.armed, case.faults = True, D.Faults(drop={tuple("111")})
    with _engine(case) as engine:
        parent = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.armed, case.faults = short, D.Faults(drop={tuple("112")})
        reads = Counter()
        rows = ledger._rows_of

        def count(pieces, columns):
            reads.update(p.work for p in pieces)
            yield from rows(pieces, columns)

        monkeypatch.setattr(ledger, "_rows_of", count)
        result = engine.retry(parent, settings=ONCE).result(timeout=WAIT)
        assert places(result) == ({"112"} if short else {"111", "112"})
        assert result.complete == (not short)
        # One read of the old and new pieces for evidence, then just
        # the surviving piece again for the independent extent check.
        assert sorted(reads.values()) == [1, 2]
        assert reads[result[0].pieces[0].work] == 2


def test_engine_loads_without_sqlite():
    import subprocess
    import sys

    code = "import sys\nsys.modules['sqlite3'] = None\nfrom cendat.engine import ledger"
    subprocess.run([sys.executable, "-B", "-c", code], check=True, capture_output=True)


@pytest.mark.parametrize("failure", ["missing", "connect", "write", "cancel"])
def test_unavailable_temporary_index_fails_retry_and_preserves_the_parent(failure, monkeypatch):
    import sys

    from cendat.contracts import CendatError

    addresses = [("1", "1", f"{n:04}") for n in range(1025)]
    case = FailingData(O.Tree(L3, addresses + [tuple("121")]), [{"state": "1"}])
    case.armed, case.failing = True, {tuple("12")}
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.failing = set()
        case.faults = D.Faults(listings={("county", ("1",)): ("1",)})
        # Cancellation while listing keeps the entire earlier result,
        # including the proof of any previously omitted branch.
        parent = engine.retry(first).result(timeout=WAIT) if failure == "cancel" else first
        before = parent.coverage
        original = D.result_places(parent, L3)
        gate = Gate()
        closed = []
        with monkeypatch.context() as patch:
            if failure == "missing":
                patch.setitem(sys.modules, "sqlite3", None)
                with _engine(small := D.TreeCase(tree("111"), [{}])) as other:
                    assert other.start(small.query).result(timeout=WAIT).complete
            else:
                import sqlite3

                connect = sqlite3.connect

                class Full(sqlite3.Connection):
                    def close(self):
                        super().close()
                        closed.append(True)

                    def execute(self, sql, *args):
                        if sql.lower().startswith("insert"):
                            raise sqlite3.OperationalError("private disk detail")
                        return super().execute(sql, *args)

                def unavailable(*args, **kw):
                    if failure == "write":
                        return connect(*args, factory=Full, **kw)
                    raise sqlite3.OperationalError("private folder detail")

                patch.setattr(sqlite3, "connect", unavailable)
            if failure == "cancel":
                patch.setattr(case, "next_outcome", lambda *a, **kw: Stall(gate))
            run = engine.retry(parent)
            if failure == "cancel":
                assert gate.wait_entered(5)
                run.cancel()
            with pytest.raises(CendatError) as caught:
                run.result(timeout=WAIT)
            assert run.state == RunState.FAILED
            assert caught.value.codes == ("engine.temporary_storage",)
            assert caught.value.issues[0].retryable
            assert "SQLite" in str(caught.value) and "detail" not in str(caught.value)
            if failure == "write":
                assert closed == [True]
        assert parent.coverage == before and D.result_places(parent, L3) == original
        assert len(original) == (1 if failure == "cancel" else len(addresses))
        case.armed = False
        result = engine.retry(parent).result(timeout=WAIT)
        assert result.complete and result[0].n_rows == len(addresses) + 1
