"""The first boundary lookup indexes every row, including rows without a feature."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from cendat.contracts import RunStateError
from cendat.engine import store as S
from cendat.testing import ReferenceEngine, Scenario, county_case

from .test_store import feature, make_set, result_of, rows


def test_all_900_boundary_lookups_share_one_scan(key, monkeypatch):
    counties = [f"{i:03d}" for i in range(900)]
    case = county_case({"10": counties}, geometry=True)
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query).result(timeout=60) as result:
            table = result[0]
            geometry = table.geometry
            assert result.complete and geometry.n_features == 900
            original = table._geoid_blocks
            scans = 0

            def counted():
                nonlocal scans
                scans += 1
                yield from original()

            monkeypatch.setattr(table, "_geoid_blocks", counted)
            before = S.held_bytes(result)
            charged = result.retained_bytes
            for i, county in enumerate(counties):
                assert geometry.rows(f"0500000US10{county}") == (i,)
            assert scans == 1
            assert S.held_bytes(result) - before == geometry._index_bytes() > 0
            assert result.retained_bytes == charged
        assert geometry._index_bytes() == 0


def test_index_keeps_repeated_and_unmatched_rows_and_follows_the_lease():
    first, second = rows("10", 2)
    used, missing, unused = first[3], second[3], "0500000US99999"
    features = {g: feature(g, 1) for g in (used, unused)}
    segments = [
        S.Segment.from_rows(pair, range(len(first)))
        for pair in ((first, second), (second, first))
    ]
    table = make_set(features=features, segs=segments)
    geometry = table.geometry
    with result_of([table]) as result:
        before = S.held_bytes(table)
        assert geometry.rows(used) == (0, 3)
        assert geometry.feature(missing) is None and geometry.rows(missing) == (1, 2)
        assert geometry.rows(unused) == () and geometry.unused == 1
        indexed = S.held_bytes(table)
        assert indexed > before
        lease = result.lease()
        try:
            result.close()
            assert S.held_bytes(table) == indexed
            assert lease.features(0) == {used: features[used]}
            with pytest.raises(RunStateError):
                geometry.rows(used)
        finally:
            lease.release()
        assert geometry._index_bytes() == 0
        assert S.held_bytes(table) == 0


def test_close_during_first_lookup_releases_index_when_the_read_ends(monkeypatch):
    table = make_set(features={})
    geometry = table.geometry
    original = table._geoid_blocks
    scanned, resume = threading.Event(), threading.Event()

    def pause_after_scan():
        yield from original()
        scanned.set()
        assert resume.wait(10)

    monkeypatch.setattr(table, "_geoid_blocks", pause_after_scan)
    with result_of([table]) as result, ThreadPoolExecutor(max_workers=1) as pool:
        lookup = pool.submit(geometry.rows, "0500000US10000")
        try:
            assert scanned.wait(10)
            result.close()
            assert result.retained_bytes > 0
        finally:
            resume.set()
        assert lookup.result(timeout=10) == (0,)
        assert result.retained_bytes == geometry._index_bytes() == 0


def test_close_between_identifier_blocks_keeps_the_lookup_alive(monkeypatch):
    data = rows("10", 4200)
    key = data[-1][3]
    table = make_set(features={key: feature(key, 1)}, segs=[S.Segment.from_rows(data, range(7))])
    geometry = table.geometry
    original = table._geoid_blocks
    first, resume = threading.Event(), threading.Event()

    def paused():
        blocks = iter(original())
        block = next(blocks)
        assert len(block) == 4096
        yield block
        first.set()
        assert resume.wait(10)
        yield from blocks

    monkeypatch.setattr(table, "_geoid_blocks", paused)
    with result_of([table]) as result, ThreadPoolExecutor(max_workers=1) as pool:
        lookup = pool.submit(geometry.rows, key)
        try:
            assert first.wait(10)
            result.close()
            assert result.retained_bytes > 0
        finally:
            resume.set()
        assert lookup.result(timeout=10) == (4199,)
        assert result.retained_bytes == geometry._index_bytes() == 0
        with pytest.raises(RunStateError):
            geometry.rows(key)


def test_index_costs_memory_even_when_no_boundary_matches():
    table = make_set(features={})
    geometry = table.geometry
    with result_of([table]) as result:
        assert geometry.matched_rows == geometry.n_features == 0
        before, charged = result.held_bytes, result.retained_bytes
        assert geometry.rows("0500000US10000") == (0,)
        assert result.held_bytes - before == geometry._index_bytes() > 0
        assert result.retained_bytes == charged
    assert geometry._index_bytes() == result.retained_bytes == 0
