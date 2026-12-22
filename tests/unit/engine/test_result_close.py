"""A concurrent close lets a bounded read finish and stops a stream at its next step."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from cendat.contracts import RunStateError
from cendat.engine import export
from cendat.engine.store import StoredFragment

from .test_store import COLUMNS, feature, make_set, result_of

KEY = "0500000US10000"
WAIT = 10


def _result():
    s = make_set(features={KEY: feature(KEY, 1), "0500000US44003": feature("0500000US44003", 5)})
    s.fragments = (StoredFragment("w000003", "p000001", COLUMNS, s.pieces[0].segment),)
    return result_of([s, make_set()])


def _answers(result, view):
    table = result[0]
    fragment = table.fragments[0]
    return {
        "set": lambda: table.page(1, 6),
        "column": lambda: table.column("state"),
        "geoid": lambda: table.geoid(0),
        "stack": lambda: view.page(6, 9),
        "stack-column": lambda: view.column("state"),
        "lookup": lambda: table.geometry.rows(KEY),
        "feature": lambda: table.geometry.feature(KEY),
        "fragment": lambda: fragment.page(0, 1),
        "cells": lambda: fragment.cells("state"),
        "partition": lambda: result.segments_of("p000001"),
        "fragments": lambda: result.fragments_of("p000001"),
    }


@pytest.mark.parametrize("which", ["set", "column", "geoid", "stack", "stack-column", "lookup",
                                   "feature", "fragment", "cells", "partition", "fragments"])
def test_bounded_read_finishes_but_new_reads_are_refused(which, monkeypatch):
    with _result() as result, ThreadPoolExecutor(max_workers=1) as pool:
        read = _answers(result, result.view())[which]
        expected = read()
        admitted, resume = threading.Event(), threading.Event()
        guard = result._reading

        @contextmanager
        def gated():
            with guard():
                admitted.set()
                assert resume.wait(WAIT)
                yield

        monkeypatch.setattr(result, "_reading", gated)
        future = pool.submit(read)
        future.add_done_callback(lambda _: admitted.set())
        try:
            assert admitted.wait(WAIT) and not future.done()
            result.close()
            assert result.retained_bytes > 0
            with pytest.raises(RunStateError):
                read()
        finally:
            resume.set()
        assert future.result(timeout=WAIT) == expected
        assert result.retained_bytes == 0
        with pytest.raises(RunStateError):
            read()


@pytest.mark.parametrize("which", ["features", "set-batches", "view-batches", "records", "view-records", "sets"])
def test_close_stops_iterators_even_during_an_earlier_read(which):
    with _result() as result, ThreadPoolExecutor(max_workers=1) as pool:
        view = result.view()
        make = {
            "features": result[0].geometry.features,
            "set-batches": lambda: result[0].batches(2),
            "view-batches": lambda: view.batches(2),
            "records": result.to_records,
            "view-records": view.to_records,
            "sets": lambda: iter(result),
        }[which]
        stream = make()
        first = next(stream)
        with result._reading():
            pool.submit(result.close).result(timeout=WAIT)
            assert result.retained_bytes > 0
            with pytest.raises(RunStateError):
                next(stream)
            with pytest.raises(RunStateError):
                next(make())
        assert result.retained_bytes == 0 and first is not None
        with pytest.raises(RunStateError):
            next(make())


@pytest.mark.parametrize("which", ["result", "view"])
def test_close_between_exported_rows_keeps_destination_intact(tmp_path, monkeypatch, which):
    with _result() as result, ThreadPoolExecutor(max_workers=1) as pool:
        owner = result if which == "result" else result.view()
        path = tmp_path / "output.csv"
        path.write_bytes(b"old")
        original = export._rows
        first, resume = threading.Event(), threading.Event()

        def rows(*args, **kwargs):
            it = original(*args, **kwargs)
            yield next(it)
            first.set()
            assert resume.wait(WAIT)
            yield from it

        monkeypatch.setattr(export, "_rows", rows)
        with result._reading():
            future = pool.submit(owner.to_csv, path)
            try:
                assert first.wait(WAIT)
                result.close()
            finally:
                resume.set()
            with pytest.raises(RunStateError):
                future.result(timeout=WAIT)
            with pytest.raises(RunStateError):
                owner.to_csv(path)
        assert result.retained_bytes == 0
        assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == b"old"


@pytest.mark.parametrize("kind", ["position", "present", "sources", "empty-page", "empty-stream", "view-records"])
def test_preexisting_view_refuses_new_reads_during_close(kind):
    with _result() as result, ThreadPoolExecutor(max_workers=1) as pool:
        view, empty = result.view(), result.view(sets=[])
        read = {
            "position": lambda: view.row_id(0),
            "present": lambda: view.present("state"),
            "sources": lambda: view.column_sources("state"),
            "empty-page": lambda: empty.page(0, 1),
            "empty-stream": lambda: list(empty.batches()),
            "view-records": view.to_records,
        }[kind]
        with result._reading():
            pool.submit(result.close).result(timeout=WAIT)
            with pytest.raises(RunStateError):
                read()
        with pytest.raises(RunStateError):
            read()


@pytest.mark.parametrize("replace", [False, True])
def test_close_between_archive_features_leaves_no_partial_folder(tmp_path, monkeypatch, replace):
    from pathlib import Path

    from cendat.engine import archive

    source = Path(__file__).parent / "fixtures" / "archives" / "complete_geometry"
    output = tmp_path / "saved"
    with archive.load_result(source) as result, ThreadPoolExecutor(max_workers=1) as pool:
        if replace:
            result.save(output)
        before = {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}
        original = archive._write_file
        first, resume = threading.Event(), threading.Event()

        def gated(path, chunks):
            if path.parent.name != "geometry":
                return original(path, chunks)

            def lines():
                stream = iter(chunks)
                yield next(stream)
                first.set()
                assert resume.wait(WAIT)
                yield from stream

            return original(path, lines())

        monkeypatch.setattr(archive, "_write_file", gated)
        future = pool.submit(result.save, output, overwrite=replace)
        try:
            assert first.wait(WAIT)
            result.close()
            assert result.retained_bytes > 0
            with pytest.raises(RunStateError):
                result.save(tmp_path / "late")
        finally:
            resume.set()
        with pytest.raises(RunStateError):
            future.result(timeout=WAIT)
        assert result.retained_bytes == 0
        assert list(tmp_path.iterdir()) == ([output] if replace else [])
        assert {p: p.read_bytes() for p in output.rglob("*") if p.is_file()} == before


def test_archive_estimate_uses_one_guard_through_its_feature_read(monkeypatch):
    from pathlib import Path

    from cendat.engine import archive

    source = Path(__file__).parent / "fixtures" / "archives" / "complete_geometry"
    with archive.load_result(source) as result, ThreadPoolExecutor(max_workers=1) as pool:
        original = archive._estimate
        admitted, resume = threading.Event(), threading.Event()

        def gated(owner):
            admitted.set()
            assert resume.wait(WAIT)
            return original(owner)

        monkeypatch.setattr(archive, "_estimate", gated)
        future = pool.submit(result.estimate_archive_bytes)
        try:
            assert admitted.wait(WAIT)
            result.close()
            assert result.retained_bytes > 0
            with pytest.raises(RunStateError):
                result.estimate_archive_bytes()
        finally:
            resume.set()
        assert future.result(timeout=WAIT) > 0 and result.retained_bytes == 0
