"""A read of a file that is not what it was leaves the store and the ledger as
one error, wherever it falls: ``QueryFileError``, ``file.damaged``, naming the
archive. Never as a value a caller could take for an answer (a verdict on the
rows, a column of text), and with nothing left behind."""

import pytest

from cendat.contracts import OrderKey, QueryFileError, RunSettings
from cendat.engine import blocks as K
from cendat.engine import ledger as L
from cendat.engine import load_result
from cendat.engine import store as S
from cendat.engine.execute import _Execution
from cendat.testing import Fatal, ReferenceEngine, Retryable, Rows, Scenario, county_case, tract_case, wide_case

from .catalog_support import until

STATES = {s: [f"{c:03d}" for c in range(1, 8, 2)] for s in ("01", "10", "44")}
WAIT = 10


def decimals():
    """A measure declared a whole number whose cells in one state are not."""
    case = county_case(STATES)
    universe, header = case.universes[0], tuple(c.name for c in case.columns[0])
    rows = [tuple(row[universe.position(n)] for n in header) for row in universe.select([("state", ("01",))])]
    case.on("data", Rows(header, tuple((r[0] + ".5", *r[1:]) for r in rows)), where={"state": "01"})
    return case


CASES = {
    "counties": lambda: county_case(STATES),
    "boundaries": lambda: county_case(STATES, geometry=True),
    "chunks": lambda: wide_case(60, STATES),
    "a chunk kept": lambda: wide_case(60, STATES),
    "a listing": lambda: tract_case("44", {"001": 3, "003": 4}),
    "decimals": decimals,
}


@pytest.fixture
def saved(key, tmp_path, monkeypatch):
    """``saved(name)``: an archive's folder. Nothing read of a file is kept."""
    monkeypatch.setattr(S.CACHE, "limit", 0)

    def build(name):
        case = CASES[name]()
        if name == "a chunk kept":
            case.on("data", Fatal(), where={"state": "44"}, chunk=2)
        elif name != "a listing":
            case.on("data", *[Retryable()] * 4, where={"state": "44"})
        engine = ReferenceEngine(Scenario(case), key)
        folder = tmp_path / name.replace(" ", "-")
        try:
            with engine.start(case.query).result(timeout=WAIT) as result:
                assert result.complete is (name == "a listing")
                result.save(folder)
        finally:
            engine.close()
        return folder

    return build


def refused(exc, folder):
    assert isinstance(exc, QueryFileError) and exc.codes == ("file.damaged",), repr(exc)
    assert folder.name in str(exc) and "changed or cut short" in str(exc)
    assert not isinstance(exc, (ValueError, OSError))  # which code far from here takes for something else


def failing_in_turn(call, folder, between=lambda: None):
    """Make every read of a file that ``call`` makes fail in turn, that one
    only; each time the one error comes out. How many there were."""
    real = K.FileSource.read
    n = 0
    while True:
        n += 1
        assert n < 500
        seen = [0]

        def read(self, offset, length):
            seen[0] += 1
            if seen[0] == n:
                raise K.BlockDamaged("made to fail")
            return real(self, offset, length)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(K.FileSource, "read", read)
            try:
                call()
            except BaseException as exc:  # noqa: BLE001 - looked at here
                assert seen[0] >= n
                refused(exc, folder)
            else:
                if seen[0] < n:
                    return n - 1
                raise AssertionError(f"read {n} failed, and there was an answer")
        between()


CHECKS = {
    "the whole check": L.result_problems,
    "rows": L.rows_problems,
    "geography": lambda r: S.geography_problems(r.sets),
    "types": lambda r: S.effective_columns(r[0].columns, r[0].pieces),
    "types, as they are checked": lambda r: L._type_problems(0, r[0].columns, r[0].segments),
}


@pytest.mark.parametrize("name", CASES)
def test_a_check_of_a_results_rows_never_answers_for_what_it_could_not_read(saved, name):
    folder = saved(name)
    with load_result(folder, from_disk=True) as result, load_result(folder, from_disk=False) as held:
        expected = {what: check(held) for what, check in CHECKS.items()}
        reads = {what: failing_in_turn(lambda: check(result), folder) for what, check in CHECKS.items()}
        assert reads["the whole check"] >= reads["rows"] > 2 and reads["geography"] > 2
        assert (reads["types"] > 0) is (name == "decimals")
        assert {what: check(result) for what, check in CHECKS.items()} == expected  # it was the reads, not the result
        assert result._readers == 0 and len(S.CACHE) == 0


@pytest.mark.parametrize("name", [n for n in CASES if n != "a listing"])
def test_what_a_retry_assembles_of_an_unreadable_parent_is_that_error(saved, key, name):
    """Where a retry reads its parent: the comparison of places, the sharing
    of blocks, the checks of rows and codes, the columns' types. Each read fails
    in turn, and what leaves the assembly is the error, the first time it is
    tried; afterwards nothing of it is held."""
    folder = saved(name)
    real, assemble = K.FileSource.read, _Execution.assemble
    n = 0
    while True:
        n += 1
        assert n < 500
        seen, first = [0], []

        def read(self, offset, length):
            seen[0] += 1
            if seen[0] == n:
                raise K.BlockDamaged("made to fail")
            return real(self, offset, length)

        def watched(self, *a, **kw):
            try:
                out = assemble(self, *a, **kw)
            except BaseException as exc:
                first.append(exc)
                raise
            first.append(None)
            return out

        engine = ReferenceEngine(Scenario(CASES[name]()), key)
        parent = load_result(folder, from_disk=True)
        (files,) = parent.holders
        tokens = {p.segment.sealed_block.token for p in parent[0].pieces}
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(K.FileSource, "read", read)
                patch.setattr(_Execution, "assemble", watched)
                run = engine.retry(parent, settings=RunSettings(retries=0))
                assert run.wait(WAIT)
            try:
                run.result(timeout=WAIT).close()
            except QueryFileError as exc:
                refused(exc, folder)
            except Exception:  # noqa: BLE001 - how a run ends is not looked at here
                pass
            if seen[0] < n:
                assert first == [None]
                break
            if first:  # else it failed before anything was assembled
                refused(first[0], folder)
            # A run that failed may be seen to have ended a moment before its hold on the parent is given up.
            assert until(lambda: parent._leases == 0, WAIT) and parent._readers == 0 and not parent.closed
        finally:
            engine.close()
            parent.close()
        assert files.closed and not [k for k in [*S.CACHE._idle, *S.CACHE._pinned] if k[0] in tokens]
    assert n > 4


def test_a_retry_of_a_result_in_memory_does_not_look_at_its_file(saved, key):
    folder = saved("counties")
    engine = ReferenceEngine(Scenario(county_case(STATES)), key)
    try:
        with load_result(folder, from_disk=False) as parent:
            with open(folder / "sets" / "0000.bin", "r+b") as f:
                f.truncate(10)
            with engine.retry(parent).result(timeout=WAIT) as child:
                assert child.complete and [c.effective_type for c in child[0].columns[:2]] == ["int", "int"]
                assert child[0].page(0, 12).rows
    finally:
        engine.close()


def _flip(path, at):
    with open(path, "r+b") as f:
        f.seek(at)
        byte = f.read(1)[0]
        f.seek(at)
        f.write(bytes([byte ^ 0xFF]))


def test_a_shared_column_that_went_bad_is_an_error_at_its_first_read(saved, key):
    """A retry shares a column of its parent it has no need to read. Its bytes
    change afterwards, or had changed already: whoever reads it is told."""
    folder = saved("counties")
    for before in (True, False):
        engine = ReferenceEngine(Scenario(county_case(STATES)), key)
        parent = load_result(folder, from_disk=True)
        try:
            spots = {p.segment.sealed_block.offset + p.segment.sealed_block.layout.starts[0] + 20 for p in parent[0].pieces}
            if before:
                for at in spots:
                    _flip(folder / "sets" / "0000.bin", at)
            child = engine.retry(parent).result(timeout=WAIT)
            parent.close()
            if not before:
                for at in spots:
                    _flip(folder / "sets" / "0000.bin", at)
            assert child.complete and child[0].columns[0].effective_type == "int"
            good = child[0].page(0, 12, columns=["B01001_002E", "county"], typed=True).rows
            assert len(good) == 12 and all(isinstance(a, int) for a, _ in good)
            for read in (lambda: child[0].column(0), lambda: child[0].column(0, typed=True), lambda: child[0].page(0, 1),
                         lambda: list(child.to_records())):
                with pytest.raises(QueryFileError) as info:
                    read()
                refused(info.value, folder)
            child.close()
        finally:
            parent.close()
            engine.close()
            for at in spots:
                _flip(folder / "sets" / "0000.bin", at)  # as it was


def _paths(result, tmp_path):
    """Every way a caller reads rows, by name."""
    s, view = result[0], result.view()
    n = s.n_rows
    (fragment,) = s.fragments
    piece = result.segments_of("p000001")[0] if hasattr(result, "segments_of") else S.lease_result(result).segments_of("p000001")[0]
    block = piece.segment.sealed_block
    ways = {
        "page": lambda: s.page(0, n), "typed page": lambda: s.page(0, n, typed=True), "one row": lambda: s.page(1, 2),
        "column": lambda: s.column(0), "typed column": lambda: s.column(0, typed=True), "take": lambda: s.take([1, 0]),
        "geoid": lambda: s.geoid(0), "geoids": lambda: s.geoids(), "geoids_at": lambda: s.geoids_at([1]),
        "view page": lambda: view.page(0, n), "view column": lambda: view.column("state"), "view take": lambda: view.take([1]),
        "order": lambda: view.order([OrderKey(column="county", descending=True)]),
        "records": lambda: list(result.to_records(allow_incomplete=True)),
        "csv": lambda: result.to_csv(tmp_path / "out.csv", allow_incomplete=True),
        "tabulate": lambda: result.tabulate("state", allow_incomplete=True),
        "save": lambda: result.save(tmp_path / "again"),
        "fragment": lambda: fragment.page(0, fragment.n_rows), "fragment cells": lambda: fragment.segment.cells(0),
        "piece": lambda: piece.cells(0), "piece's numbers": lambda: piece.type_errors(1, "int"),
        "piece's misfits": lambda: piece.int_misfits(0), "piece's exactness": lambda: piece.inexact_ints(0),
        "segment": lambda: piece.segment.cells(1), "segment's column": lambda: piece.segment.column(0),
        "rows in pieces": lambda: list(block.pieces([0], budget=100)), "a copy": lambda: block.copy(len),
    }
    for name, module in (("to_polars", "polars"), ("to_pandas", "pandas")):
        try:
            __import__(module)
        except ImportError:
            continue
        ways[name] = lambda name=name: getattr(result, name)(allow_incomplete=True)
    return ways


def test_every_way_of_reading_rows_gives_the_one_error(saved, tmp_path):
    folder = saved("a chunk kept")
    with load_result(folder, from_disk=True) as result:
        ways = _paths(result, tmp_path)
        with open(folder / "sets" / "0000.bin", "r+b") as f:
            f.truncate(4)
        for name, read in ways.items():
            with pytest.raises(Exception) as info:  # noqa: PT011 - which, is looked at next
                read()
            assert isinstance(info.value, QueryFileError), (name, info.value)
            refused(info.value, folder)
        assert result._readers == 0 and not (tmp_path / "out.csv").exists() and not (tmp_path / "again").exists()
